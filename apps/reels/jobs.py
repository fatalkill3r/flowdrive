import json
import logging
import os
import shutil
import signal
import time
import subprocess
import tempfile
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files import File as DjangoFile
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.analytics.events import reel_event
from apps.activity.models import Activity
from apps.files.models import File
from apps.files.services.metadata import unique_name
from apps.files.services.storage import (
    StorageError,
    open_file,
    physical_delete,
    save_file,
    stage_video,
)
from apps.notifications.services.notifications import notify_user

from .access import PRESETS, default_destination, long_destination, folder_name, remember_channel, require_access
from .batches import distinct_plans, used_ranges
from .design import SILENT_BED, builtin_entry
from .models import ChannelUpload, ReelAnalysis, ReelClip, ReelJob, ReelTopic, YouTubeRecording
from .pipeline import DOWNLOAD_FAILED, SPEECH_PENDING

log = logging.getLogger("filebox")
S = ReelJob.State
ENDING_REVIEW = "Review the ending before exporting. Choose a closing sentence in the editor, then include the reel."


class AnalysisEnded(Exception):
    pass


def directory(job):
    return settings.REEL_WORK_ROOT / str(job.uuid)


def engine(job, action, options, *, work=None, progress=None):
    expected = {"prepare": S.PREPARING, "export": S.RENDERING, "more": S.PREPARING}.get(action, S.REVIEW)
    work = work or directory(job)
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    if action == "more" and options.get("monitored"):
        from .transcripts import prepare_selection
        try:
            prepare_selection(job, work)
        except Exception:
            # The recording has already been verified. Discovery will retry
            # indexing independently even when its cache is temporarily down.
            log.exception("Deferring search index for channel batch %s", job.uuid)
    elif action in ("initial","more","topic") and "indexed_phrases" not in options:
        from .transcripts import reuse
        reuse(job,work)
    (work / "options.json").write_text(json.dumps(options, ensure_ascii=False))
    with (work / "engine.log").open("ab") as logs:
        args = [
            settings.REEL_STUDIO_ROOT / ".venv/bin/python",
            Path(__file__).with_name("engine.py"),
            action,
            work,
        ]
        timeout_at = time.monotonic() + 6 * 3600
        with subprocess.Popen(
            args,
            env={**os.environ, "REEL_STUDIO_ROOT": str(settings.REEL_STUDIO_ROOT)},
            stdout=logs,
            stderr=logs,
            start_new_session=True,
        ) as proc:
            try:
                while True:
                    try:
                        code = proc.wait(timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        if progress: progress()
                        if time.monotonic() >= timeout_at:
                            raise ValueError("Media processing timed out. Retry the batch.")
                        active = ReelJob.objects.filter(pk=job.pk, state=expected, archived=False)
                        if action == "preview":
                            active = active.filter(revision=job.revision)
                        if not active.exists():
                            raise AnalysisEnded
            finally:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
    if code:
        reason = "Media processing failed. Retry this batch."
        with (work / "engine.log").open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 8192))
            tail = stream.read().decode(errors="replace")
        for line in reversed(tail.splitlines()):
            if line.startswith(("ValueError: ", "pipeline.NoSpeech: ", "pipeline.HindiTitleError: ")):
                reason = line.split(": ", 1)[1][:320]
                break
            if "DownloadError" in line or line.startswith("ERROR: [youtube]"):
                reason = DOWNLOAD_FAILED
                break
        raise ValueError(reason)


def notify(job, title, message):
    notify_user(job.creator, "reels", title, message, reverse("reels:detail", args=[job.uuid]))


def reuse_preview(job):
    """Each batch owns its scratch directory, including when the original is archived."""
    parent = ReelJob.objects.filter(uuid=job.followup_of, creator=job.creator).first()
    if not parent or (parent.source_id, parent.source_checksum, parent.youtube_id, parent.media_digest) != (
        job.source_id, job.source_checksum, job.youtube_id, job.media_digest
    ):
        return
    old, work = directory(parent), directory(job)
    media = work / "sources/video.mp4"
    if media.exists() or not (old / "sources/video.mp4").is_file() or not (old / "meta.json").is_file():
        return
    media.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(old / "meta.json", work / "meta.json")
    os.link(old / "sources/video.mp4", media)
    if parent.language == job.language and (old / "transcript.json").is_file():
        shutil.copyfile(old / "transcript.json", work / "transcript.json")


def prepare(job):
    require_access(job, destination=not job.auto_folder)
    options = dict(
        youtube=job.youtube_id,
        title=job.title,
        topic=job.topic,
        count=job.requested,
        hint=job.hint,
        language=job.language,
        preset=job.preset,
        max_bytes=settings.FILEBOX_MAX_UPLOAD_BYTES,
        digest=job.media_digest,
    )
    if job.source_id:
        with open_file(job.source) as source:
            options["source"] = source.name
    if job.followup_of:
        reuse_preview(job)
    if job.youtube_id and job.media_digest and not (directory(job) / "sources/video.mp4").is_file():
        options["known_channel"] = YouTubeRecording.objects.filter(pk=job.youtube_id).values("channel_id", "channel_name").first()
        from .transcripts import document, private_media
        cached = private_media(document(job=job,language=job.language))
        if cached.exists(): options["cached_youtube"] = str(cached)
    engine(job, "prepare", options)
    work = directory(job)
    meta = json.loads((work / "meta.json").read_text())
    remember_channel(job.youtube_id, meta.get("channel_id"), meta.get("channel_name"))
    if job.workflow == "topic_scan":
        prepare_topic_list(job, work, meta)
        return
    # Lists created before audio boundary checking must pass the same check before a direct export.
    legacy_edits = {}
    if job.workflow == "topic_reels" and not job.draft_at:
        scan_id = job.chosen_topics.values_list("scan_id",flat=True).first()
        if scan_id and not ReelAnalysis.objects.filter(job_id=scan_id,kind="endings",status="done").exists():
            from .topic_discovery import close_topic
            from .transcripts import document, index
            doc = document(job=job,language=job.language)
            index(doc,work)
            phrases = [(a/1000,b/1000,t) for a,b,t in doc.passages.order_by("position").values_list("start","end","text")]
            for c in job.clips.all():
                legacy_edits[c.pk] = close_topic(phrases,{"title":c.title,"ranges":c.kept},
                                                  work/"sources/video.mp4",meta["duration"],job.language,work/"closing-audio")
    plans = None
    manual = job.workflow == "manual"
    monitored = hasattr(job, "channel_upload")
    if not manual and (job.followup_of or monitored) and not job.clips.exists():
        job.media_digest = meta.get("digest", "")
        if job.youtube_id and job.media_digest:
            # The independent transcript worker removes private versions without an
            # owning batch. Persist ownership before starting a long speech index.
            active = ReelJob.objects.filter(pk=job.pk, state=S.PREPARING, archived=False)
            if not active.update(media_digest=job.media_digest):
                raise AnalysisEnded
        options.update(followup=True, monitored=monitored, excluded_ranges=[] if monitored else used_ranges(job.creator, job))
        engine(job, "more", options)
        result = json.loads((work / "analysis-result.json").read_text())
        if monitored:
            from .transcripts import retain_selection
            try:
                retain_selection(job, work)
            except Exception:
                log.exception("Could not retain speech for background repair of %s", job.uuid)
        if monitored and result.get("speech_pending"):
            with transaction.atomic():
                if not ReelJob.objects.filter(pk=job.pk, state=S.PREPARING, archived=False).update(
                    state=S.QUEUED, detail=SPEECH_PENDING, updated=timezone.now()
                ):
                    raise AnalysisEnded
                ChannelUpload.objects.filter(job=job, state="processing").update(
                    detail=SPEECH_PENDING, next_attempt=timezone.now() + timedelta(minutes=15)
                )
            return
        if monitored:
            ChannelUpload.objects.filter(job=job, state="processing", detail=SPEECH_PENDING).update(detail="")
        plans = result["clips"]
    with transaction.atomic():
        if not ReelJob.objects.filter(pk=job.pk, state__in=(S.PREPARING, S.QUEUED)).update(detail=""):
            raise AnalysisEnded
        job.refresh_from_db()
        require_access(job, destination=not job.auto_folder)
        job.title = meta["title"][:255]
        if job.auto_folder:
            job.destination = default_destination(job.creator, job.source, job.title, job.youtube_id, workspace=job.workspace)
            job.auto_folder = False
        job.duration = meta["duration"]
        job.media_digest = meta.get("digest", "")
        restoring = job.clips.exists()
        if plans is not None:
            plans = distinct_plans(plans, [] if monitored else used_ranges(job.creator, job), job.duration, job.requested)
            job.analyses.create(kind="initial" if monitored else "more", revision=job.revision, status="done", result={"clips": plans})
            for n, plan in enumerate(plans, 1):
                ReelClip.objects.create(
                    job=job, number=n, title=plan["title"], start=plan["start"], end=plan["end"],
                    center=plan["center"], cover=plan.get("cover", 0), excerpt=plan.get("excerpt", ""),
                    included=not plan.get("needs_review",False),
                )
        elif not restoring:
            for n in range(job.requested):
                start = min(job.hint, max(0, job.duration - 1))
                if n and not manual:
                    start = job.duration * n / job.requested
                ReelClip.objects.create(
                    job=job,
                    number=n + 1,
                    title=job.title[:94] + (f" · {n + 1}" if job.requested > 1 else ""),
                    start=start,
                    end=min(job.duration, start + (10 if manual else 120)),
                    ranges=[] if manual else None,
                    included=not manual,
                )
        job.state, job.detail = S.REVIEW, ""
        if job.workflow == "topic_reels" and restoring and not job.draft_at:
            job.state = S.APPROVED
            for pk, edit in legacy_edits.items():
                if edit is None:
                    job.clips.filter(pk=pk).update(included=False)
                    job.state,job.detail = S.REVIEW,ENDING_REVIEW
                else:
                    first = edit["ranges"][0]
                    job.clips.filter(pk=pk).update(start=first[0]/1000,end=first[1]/1000,
                                                   ranges=edit["ranges"],excerpt=edit["excerpt"])
        if plans is not None:
            job.detail = f"Found {len(plans)} of {job.requested} requested clips."
            if not plans:
                job.state = S.EMPTY
            elif monitored and any(p.get("needs_review") for p in plans):
                job.detail = ENDING_REVIEW
            elif monitored:
                job.state = S.APPROVED
        job.save()
        if job.state == S.REVIEW:
            job.analyses.create(kind="overview", revision=job.revision)
        if not restoring and plans is None and not manual:
            job.analyses.create(kind="initial", revision=job.revision)
        notify(job, job.get_state_display(), job.title)
    if job.state == S.EMPTY:
        shutil.rmtree(work, ignore_errors=True)


def prepare_topic_list(job, work, meta):
    from .topic_discovery import discover_topics
    from .transcripts import document, index, private_media
    from .access import JAIN_LECTURES

    active = ReelJob.objects.filter(pk=job.pk, state=S.PREPARING, archived=False)
    job.title, job.media_digest = meta["title"][:255], meta["digest"]
    if job.language == "auto":
        if meta.get("audio_language") in ("hi", "en"):
            job.language = meta["audio_language"]
        elif not meta.get("audio_language") and meta.get("channel_id") == JAIN_LECTURES:
            job.language = "hi"
    if not active.update(title=job.title, duration=meta["duration"], language=job.language, media_digest=job.media_digest):
        raise AnalysisEnded

    def progress(message):
        if not active.exists():
            raise AnalysisEnded
        (work / "progress.json").write_text(json.dumps(message))

    progress("Preparing the time-coded transcript")
    doc = document(job=job, language=job.language)
    index(doc, work)
    doc.refresh_from_db()
    if doc.status not in ("ready", "silent"):
        raise ValueError("The recording changed. Start a topic search for the current recording.")
    # A restored recording can have a ready text index with no remaining preview file.
    try:
        os.link(work / "sources/video.mp4", private_media(doc))
    except FileExistsError:
        pass
    phrases = [(a/1000, b/1000, t) for a, b, t in doc.passages.order_by("position").values_list("start","end","text")]
    topics = discover_topics(phrases, job.language, progress, work / "topic-cache",
                             media=work / "sources/video.mp4", duration=doc.duration)
    with transaction.atomic():
        if not active.update(state=S.TOPICS, detail="", updated=timezone.now()):
            raise AnalysisEnded
        ReelTopic.objects.bulk_create([ReelTopic(scan=job, **topic) for topic in topics])
        job.analyses.create(kind="endings",status="done")
        notify(job, "Reel topics ready", f"{len(topics)} topics found in {job.title}")
    shutil.rmtree(work, ignore_errors=True)


def import_clip(job, clip, path):
    """One transaction per approved clip. A stable storage token recovers abandoned writes."""
    token = str(clip.output_key)
    orphan = SimpleNamespace(storage_path=token[:2] + "/" + token)
    wrote = False

    def check_active():
        if not ReelJob.objects.filter(pk=job.pk, state=S.RENDERING, archived=False).exists():
            raise AnalysisEnded

    staged = nullcontext()
    if job.manual_format and not clip.saved_at:
        require_access(job)
        from .pipeline import save
        save(directory(job) / "progress.json", "Saving " + clip.title)
        staged = stage_video(path, token, check_active)
    try:
        with staged as upload, transaction.atomic():
            # Acquire SQLite's write lock before checking access, quota and the import ledger.
            if not ReelJob.objects.filter(pk=job.pk, archived=False).exclude(
                state__in=(S.CANCELLING, S.CANCELLED, S.DELETING)
            ).update(detail="Saving " + clip.title, updated=timezone.now()):
                raise AnalysisEnded
            job.refresh_from_db()
            clip.refresh_from_db()
            require_access(job)
            if clip.saved_at:
                return
            physical_delete(orphan)
            owner = job.destination.owner
            display = clip.title
            if job.style_snapshot:
                display += " – " + job.style_snapshot["name"]
            name = unique_name(
                File, owner, "folder", job.destination, folder_name(display) + ".mp4", "display_name"
            )
            with path.open("rb") as stream:
                stored, relative, checksum = save_file(DjangoFile(stream), owner, storage_token=token, staged=upload)
                wrote = True
            clip.output = File.objects.create(
                owner=owner,
                folder=job.destination,
                display_name=name,
                stored_name=stored,
                storage_path=relative,
                checksum=checksum,
                size=path.stat().st_size,
                mime_type="video/mp4",
                extension="mp4",
            )
            clip.saved_at = timezone.now()
            clip.save(update_fields=["output", "saved_at"])
            Activity.objects.create(
                user=job.creator,
                action="upload",
                object_name=name,
                object_uuid=clip.output.uuid,
                metadata={
                    "reel_job": str(job.uuid),
                    "source": str(job.source.uuid) if job.source_id else job.youtube_id,
                },
            )
    except Exception:
        if wrote:
            physical_delete(orphan)
        raise


def render_options(job,clips):
    rows = [
        dict(
            id=f"reel-{c.number:02}",
            title=c.title,
            start=c.start,
            end=c.end,
            ranges=c.kept,
            video_format=job.manual_format,
            effects=c.effects,
            exposure=c.exposure,
            center=c.center,
            cover=c.cover,
            number=c.number,
            music=(c.number - 1) % 5,
            template=c.template_snapshot or job.template_snapshot or (
                builtin_entry(job.preset) if any(c.effects.get(k) for k in ("autoLight", "autoSpeaker", "autoVoice", "voiceGain")) else {}
            ),
            sound=c.sound_override
            or (c.template_snapshot or job.template_snapshot or builtin_entry(job.preset))[
                "design"
            ].get("sound", SILENT_BED),
        )
        for c in clips
    ]
    if job.manual_format:
        from .editing import manual_format
        manual_format(job.workflow, job.manual_format)
        for row, clip in zip(rows, clips):
            if job.manual_format != "vertical":
                row["template"] = builtin_entry("plain")
                row["sound"] = clip.sound_override or SILENT_BED
            elif not row["template"]:
                row["template"] = builtin_entry(job.preset)
    options = dict(clips=rows, preset=job.preset, series=PRESETS[job.preset])
    if job.style_snapshot:
        with open_file(job.source) as source:
            options.update(style=job.style_snapshot, source=source.name)
    return options


def release_unexported_topics(job):
    if job.workflow == "topic_reels":
        saved = set(job.clips.filter(saved_at__isnull=False, output__isnull=False).values_list("number", flat=True))
        claimed = job.chosen_topics.order_by("pk").values_list("pk", flat=True)
        unused = [pk for number, pk in enumerate(claimed, 1) if number not in saved]
        job.chosen_topics.filter(pk__in=unused).update(batch=None)


def review_marked_cuts(job, clips):
    task = job.analyses.filter(kind="cutcheck", revision=job.revision, status="pending").first()
    if not task:
        return True
    from .effects import timeline, tail_frames
    from .endings import resolve
    from .transcripts import document, index

    work = directory(job)
    doc = document(source=job.source,job=job,language=job.language)
    if doc:
        index(doc,work)
    phrases = [(a/1000,b/1000,t) for a,b,t in doc.passages.order_by("position").values_list("start","end","text")] if doc else []
    previous = job.analyses.filter(kind="cutcheck",status="review").order_by("-pk").first()
    old = previous.result if previous else {}
    suggestions = {}
    for clip in clips:
        rows = clip.kept
        prior = old.get(str(clip.number), {})
        if prior.get("suggested") == rows and prior.get("title") == clip.title:
            continue
        if not ReelJob.objects.filter(pk=job.pk,state=S.RENDERING,archived=False).exists():
            raise AnalysisEnded
        (work/"progress.json").write_text(json.dumps("Checking the closing words of " + clip.title))
        _, overlaps = timeline(rows,clip.effects)
        joins = sum(overlaps)/30
        topic = job.workflow == "topic_reels"
        maximum = 120-tail_frames(clip.effects)/30+joins
        if not topic:
            maximum = min(120,maximum)
        proposal = (resolve(work/"sources/video.mp4",phrases,[[a/1000,b/1000] for a,b in rows],
                            clip.title,job.duration,job.language,work/"closing-audio",
                            (90 if topic else 1)+joins,maximum)
                    if phrases else None)
        proposed = [[round(a*1000),round(b*1000)] for a,b in proposal] if proposal else []
        if proposed != rows:
            suggestions[str(clip.number)] = {"title":clip.title,"suggested":proposed}
    with transaction.atomic():
        if suggestions:
            if not ReelJob.objects.filter(pk=job.pk,state=S.RENDERING).update(
                state=S.REVIEW,detail=ENDING_REVIEW,updated=timezone.now()
            ):
                raise AnalysisEnded
            notify(job,"Review the reel ending",job.title)
        task.status = "review" if suggestions else "done"
        task.result = suggestions
        task.save(update_fields=["status","result"])
    return not suggestions


def export(job):
    require_access(job)
    clips = list(job.clips.filter(included=True, saved_at__isnull=True))
    if job.workflow == "topic_reels" and any(not 90 <= clip.finished_runtime <= 120 for clip in clips):
        raise ValueError("Each selected topic must finish between 90 and 120 seconds.")
    if clips and not review_marked_cuts(job,clips):
        return
    if clips:
        if job.manual_format:
            with transaction.atomic():
                if not ReelJob.objects.filter(pk=job.pk, state=S.RENDERING).update(detail="Preparing Long Videos"):
                    raise AnalysisEnded
                job.refresh_from_db()
                require_access(job)
                actor = job.destination.owner if job.workspace == "shared" else job.creator
                job.destination = long_destination(actor, job.source, job.destination)
                job.save(update_fields=["destination", "updated"])
        # Free each long export after import so that one batch does not retain
        # ten multi-hour copies. Saved clips are skipped when retrying.
        groups = [[c] for c in clips] if job.manual_format else [clips]
        for group in groups:
            if job.manual_format and not ReelJob.objects.filter(pk=job.pk, state=S.RENDERING).exists():
                raise AnalysisEnded
            engine(job, "export", render_options(job, group))
            for c in group:
                path = directory(job) / "reels" / f"reel-{c.number:02}.final.mp4"
                import_clip(job, c, path)
                if job.manual_format:
                    path.unlink(missing_ok=True)
    with transaction.atomic():
        if not ReelJob.objects.filter(pk=job.pk, state=S.RENDERING).update(detail=""):
            raise AnalysisEnded
        require_access(ReelJob.objects.get(pk=job.pk))
        release_unexported_topics(job)
        job.state, job.detail = S.SAVED, ""
        job.save(update_fields=["state", "detail", "updated"])
        notify(job, "Long videos saved to DhruvDrive" if job.manual_format else "Reels saved to DhruvDrive", job.title)
    shutil.rmtree(directory(job), ignore_errors=True)


def process_next(*, scans_only=False, manual_only=None):
    jobs = ReelJob.objects.filter(workflow="topic_scan") if scans_only else ReelJob.objects.exclude(workflow="topic_scan")
    if manual_only is not None:
        jobs = jobs.filter(workflow="manual") if manual_only else jobs.exclude(workflow="manual")
    stopping = jobs.filter(state__in=(S.CANCELLING, S.DELETING)).first()
    if stopping:
        # Only the worker removes scratch, after any running media subprocess has exited.
        work = directory(stopping)
        if work.exists():
            shutil.rmtree(work)
        with transaction.atomic():
            if stopping.state == S.DELETING:
                ReelJob.objects.filter(pk=stopping.pk, state=S.DELETING).delete()
            else:
                release_unexported_topics(stopping)
                stopping.analyses.filter(status__in=("running", "queued")).update(status="cancelled")
                ReelJob.objects.filter(pk=stopping.pk, state=S.CANCELLING).update(
                    state=S.CANCELLED, detail="", updated=timezone.now()
                )
        return True
    job = (jobs.filter(archived=False, state__in=[S.QUEUED, S.APPROVED])
           .exclude(state=S.QUEUED, channel_upload__next_attempt__gt=timezone.now())
           .exclude(state=S.QUEUED, channel_upload__monitor__enabled=False)
           .order_by("created").first())
    if not job:
        return False if scans_only else process_analysis(topics_only=False, manual_only=manual_only)
    preparing = job.state == S.QUEUED
    working = S.PREPARING if preparing else S.RENDERING
    if not ReelJob.objects.filter(pk=job.pk, state=job.state).update(
        state=working, work_phase="prepare" if preparing else "export", detail="Waiting for the media worker", updated=timezone.now()
    ):
        return True
    start = time.monotonic()
    if not preparing:
        reel_event(job, "REEL_RENDER_STARTED")
    try:
        (prepare if preparing else export)(job)
        if not preparing and ReelJob.objects.filter(pk=job.pk, state=S.SAVED).exists():
            from apps.audit.models import AuditEvent
            request_time = AuditEvent.objects.filter(object_uuid=job.uuid,event_type="REEL_RENDER_REQUESTED").order_by("-created_at").values_list("created_at",flat=True).first()
            metrics = {"request_seconds":round((timezone.now()-request_time).total_seconds())} if request_time else {}
            reel_event(job, "REEL_RENDER_FINISHED", seconds=round(time.monotonic() - start), **metrics)
    except AnalysisEnded:
        return True
    except Exception as exc:
        log.exception("Reel batch %s failed", job.uuid)
        reason = (
            str(exc)
            if isinstance(exc, (PermissionDenied, ValueError, StorageError))
            else "Processing was interrupted. Retry this batch."
        )
        if isinstance(exc, ValidationError):
            reason = " ".join(exc.messages)
        updated = ReelJob.objects.filter(pk=job.pk, state=working).update(
            state=S.OFFLINE if preparing and job.draft_at else S.FAILED,
            detail=reason[:500],
            updated=timezone.now(),
        )
        if updated:
            if not preparing:
                reel_event(job, "REEL_RENDER_FAILED", seconds=round(time.monotonic() - start))
            notify(job, "Reel batch needs attention", reason[:450])
    return True


def analyze_topic(task, job, options):
    from . import topics

    original = directory(job)
    settings.REEL_WORK_ROOT.mkdir(parents=True, exist_ok=True)
    # Topic work can overlap a render or an overview. Only the prepared source is shared.
    with tempfile.TemporaryDirectory(dir=settings.REEL_WORK_ROOT, prefix=f".topic-task-{task.pk}-") as temp:
        stage = Path(temp)
        for name in ("sources", "meta.json"):
            (stage / name).symlink_to(original / name)
        doc = topics.ready_document(job)
        state = dict(task.result)

        def update(message, passages=None, verified=False):
            if (
                state.get("message") == message
                and (passages is None or state.get("passages") == passages)
                and state.get("verified", False) == verified
            ):
                return
            state["message"] = message
            state["verified"] = verified
            if passages is not None:
                state["passages"] = passages
            active = ReelAnalysis.objects.filter(pk=task.pk, status="running", job__state=S.REVIEW, job__archived=False)
            if task.kind == "extension":
                active = active.filter(job__revision=task.revision)
            if not active.update(result=state):
                raise AnalysisEnded

        if doc and task.kind == "extension":
            options["indexed_phrases"] = [
                (a / 1000, b / 1000, text)
                for a,b,text in doc.passages.order_by("position").values_list("start","end","text")
            ]
        elif doc:
            phrases = [
                (a / 1000, b / 1000, t)
                for a, b, t in doc.passages.order_by("position").values_list("start", "end", "text")
            ]
            update("Looking for topic words in the recording’s language…")
            try:
                terms = topics.search_terms(options["topic"], " ".join(p[2] for p in phrases[:4])[:450])
            except (OSError, ValueError, KeyError, TypeError):
                terms = [options["topic"]]
            scores, evidence = topics.anchors(doc, options["scope"], terms)
            options.update(
                indexed_phrases=phrases,
                candidate_groups=topics.candidate_groups(scores, phrases, options["scope"]),
                search_terms=terms,
            )
            update(
                "AI is reviewing matching passages in context…"
                if scores
                else "Checking the full transcript for related ideas…",
                topics.preview_matches(doc, scores, evidence, options["target"], options["scope"]),
            )
        else:
            for source in [original / "transcript.json", *original.glob("*.json3")]:
                if source.is_file():
                    shutil.copyfile(source, stage / source.name)

        def progress():
            path = stage / "topic-progress.json"
            if path.exists():
                report = json.loads(path.read_text())
                update(report["message"], report.get("passages"), report.get("verified", False))

        if task.kind == "extension":
            search = job.analyses.get(pk=options["search"], kind="topic")
            options["other_matches"] = [[p["start"], p["end"]] for p in search.result.get("passages", [])]
        engine(job, "topic", options, work=stage, progress=progress)
        return json.loads((stage / "analysis-result.json").read_text())


def process_analysis(*, topics_only=None, manual_only=None):
    tasks = ReelAnalysis.objects.filter(status="queued", job__state=S.REVIEW, job__archived=False)
    if manual_only is not None:
        tasks = tasks.filter(job__workflow="manual") if manual_only else tasks.exclude(job__workflow="manual")
    if topics_only is True:
        tasks = tasks.filter(kind__in=["topic", "extension"])
    elif topics_only is False:
        tasks = tasks.exclude(kind__in=["topic", "extension"])
    task = tasks.select_related("job").order_by("pk").first()
    if not task:
        return False
    if not ReelAnalysis.objects.filter(pk=task.pk, status="queued").update(status="running"):
        return True
    job = task.job
    try:
        require_access(job)
        if task.kind == "extension" and task.revision != job.revision:
            raise AnalysisEnded
        options = dict(
            language=job.language,
            topic=job.topic,
            hint=job.hint,
            count=job.requested,
            preset=job.preset,
            duration=job.duration,
        )
        options.update(task.parameters)
        if (
            task.kind == "initial"
            and ReelJob.objects.filter(creator=job.creator, followup_of__isnull=False).exists()
        ):
            options["excluded_ranges"] = used_ranges(job.creator, job)
        if task.kind == "preview":
            for old in job.analyses.filter(kind="preview", status="done").exclude(revision=task.revision):
                (directory(job) / f"preview-{old.pk}.mp4").unlink(missing_ok=True)
            if task.revision != job.revision:
                raise AnalysisEnded
            clip = job.clips.get(number=task.parameters["number"])
            job.manual_format = task.parameters.get("video_format", job.manual_format)
            options = render_options(job, [clip])
            if "proposal" in task.parameters:
                options["clips"] = [task.parameters["proposal"]]
            options["preview_id"] = task.pk
        if task.kind in ("topic", "extension"):
            if task.kind == "topic":
                # A queued search can outlive the worker configuration that created it.
                from .pipeline import llm_model
                if task.parameters.get("model") != llm_model():
                    task.parameters = {**task.parameters, "model": llm_model()}
                    task.save(update_fields=["parameters"])
            result = analyze_topic(task, job, options)
        else:
            if task.kind == "picture" and "session" in task.parameters:
                def check_picture():
                    if not ReelAnalysis.objects.filter(pk=task.pk, status="running").exists():
                        raise AnalysisEnded

                engine(job, task.kind, options, progress=check_picture)
            else:
                engine(job, task.kind, options)
            result = (
                {}
                if task.kind in ("overview", "preview")
                else json.loads((directory(job) / "analysis-result.json").read_text())
            )
        if task.kind == "preview":
            report = directory(job) / f"preview-{task.pk}.json"
            if report.exists():
                result = json.loads(report.read_text())
                report.unlink()
        with transaction.atomic():
            active = ReelAnalysis.objects.filter(
                pk=task.pk, status="running", job__state=S.REVIEW, job__archived=False
            )
            if task.kind == "extension":
                active = active.filter(job__revision=task.revision)
            if not active.update(status="done", result=result):
                raise AnalysisEnded
            job.refresh_from_db()
            require_access(job)
        if task.kind == "preview" and "proposal" in task.parameters:
            variants = job.analyses.filter(kind="preview", revision=task.revision, status="done",
                                          parameters__number=clip.number, parameters__has_key="proposal")
            for old in variants.order_by("-pk")[3:]:
                if variants.filter(pk=old.pk).update(status="cancelled"):
                    (directory(job) / f"preview-{old.pk}.mp4").unlink(missing_ok=True)
    except AnalysisEnded:
        ReelAnalysis.objects.filter(pk=task.pk).update(status="cancelled", result={})
    except Exception as exc:
        log.exception("Reel analysis %s failed", task.pk)
        reason = (
            str(exc) if isinstance(exc, (ValueError, PermissionDenied)) else "Analysis was interrupted."
        )
        result = {"message": reason[:300]}
        if task.kind in ("topic", "extension") and not isinstance(exc, PermissionDenied):
            previous = (
                ReelAnalysis.objects.filter(pk=task.pk, status="running")
                .values_list("result", flat=True)
                .first()
                or {}
            )
            if previous.get("passages"):
                result = {
                    **previous,
                    "message": "AI review was interrupted. The passages found so far are available.",
                }
        ReelAnalysis.objects.filter(pk=task.pk, status="running").update(status="failed", result=result)
    return True


def expire_drafts():
    cutoff = timezone.now() - timedelta(days=7)
    for job in ReelJob.objects.filter(state__in=[S.REVIEW, S.FAILED], updated__lt=cutoff):
        if job.draft_at and job.state == S.FAILED:
            continue  # Retain an approved snapshot and partial exports for retry.
        state = S.OFFLINE if job.draft_at else S.EXPIRED
        detail = (
            "Restore the preview to continue editing."
            if job.draft_at
            else "Start a new manual draft to continue editing." if job.workflow == "manual"
            else "Start a new batch to generate fresh suggestions."
        )
        if job.youtube_id and job.draft_at and not job.media_digest:
            import hashlib

            media = directory(job) / "sources/video.mp4"
            if not media.exists():
                continue
            with media.open("rb") as stream:
                job.media_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if ReelJob.objects.filter(pk=job.pk, state=job.state, updated__lt=cutoff).update(
            state=state, detail=detail, media_digest=job.media_digest
        ):
            if state == S.EXPIRED:
                release_unexported_topics(job)
            shutil.rmtree(directory(job), ignore_errors=True)
    # Clear workspaces left by deletion of an account or a restart after the saved transaction.
    for entry in settings.REEL_WORK_ROOT.iterdir():
        if entry.is_dir() and len(entry.name) == 36:
            if not ReelJob.objects.exclude(state__in=[S.SAVED, S.EXPIRED, S.CANCELLED, S.EMPTY, S.TOPICS]).filter(uuid=entry.name).exists():
                shutil.rmtree(entry, ignore_errors=True)
