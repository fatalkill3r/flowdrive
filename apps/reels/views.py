import json
import math
import re
import uuid
from pathlib import Path

from django.contrib import messages
from django.core.paginator import Paginator
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404, HttpResponse, JsonResponse, FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.files.models import File
from apps.accounts.models import Profile
from apps.files.services.storage import open_file, usage_summary
from apps.sharing.services.permissions import can_preview, shared_root, studio_scope

from apps.analytics.events import reel_event
from .access import (
    LANGUAGES,
    PRESETS,
    choices,
    eligible,
    require_access,
    writable,
    youtube_recording,
)
from .workspaces import LABELS, destination_scope, visible_jobs, workspace_root
from . import batches, topics
from .editing import editor_row, intervals, manual_format, read_edit
from .effects import PICTURE_VERSION, merged_ranges, validate as validate_effects, finished_frames
from .jobs import directory, render_options
from .media import stream_video
from .models import ReelJob
from .design import MATRICES, TRACKS, valid_sound, layout
from .styles import looks, selected_look, clip_look

S = ReelJob.State


def clock(seconds):
    minutes, sec = divmod(round(seconds, 2), 60)
    return f"{int(minutes)}:{sec:05.2f}".rstrip("0").rstrip(".")


def parse_time(value):
    if not re.fullmatch(r"(?:\d{1,6}:)?\d{1,6}(?:\.\d{1,3})?", value or ""):
        raise ValueError
    if ":" in value:
        minutes, seconds = value.split(":")
        if float(seconds) >= 60:
            raise ValueError
        return int(minutes) * 60 + float(seconds)
    return float(value)


@login_required
def studio(request):
    files, folders = choices(request.user)
    data = request.POST if request.method == "POST" else request.GET
    catalog = looks(request.user)
    selected = next((f for f in files if str(f.uuid) == data.get("source")), None)
    if request.method == "GET" and data.get("source") and not selected:
        raise Http404
    mode = data.get("mode", "file" if selected else "youtube")
    creation = data.get("creation", "automatic")
    error = ""
    if request.method == "POST":
        try:
            video_id, hint = "", 0
            if mode == "youtube":
                video_id, hint = youtube_recording(data.get("url", ""))
                selected = None
            elif mode != "file" or not eligible(request.user, selected):
                raise ValidationError("Choose a video you own or can edit.")
            if creation not in ("automatic", "manual"):
                raise ValidationError("Choose how to create your reels.")
            output = data.get("output", "short")
            video_format = data.get("format", "original") if output == "long" else ""
            try:
                if output not in ("long", "short") or (output == "long" and not video_format):
                    raise ValueError
                manual_format(creation, video_format)
            except ValueError:
                raise ValidationError("Choose a valid manual video format.")
            count = int(data.get("count", 1 if creation == "manual" else 3))
            language = data.get("language", "auto")
            chosen = selected_look(catalog, data.get("template", data.get("preset", "plain")))
            preset = "weekly" if layout(chosen["design"]) == "framed" else "plain"
            if chosen["key"] in PRESETS:
                preset = chosen["key"]
            if not 1 <= count <= 10 or language not in LANGUAGES:
                raise ValidationError("Check the reel count and language.")
            choice = data.get("destination", "")
            destination = next((f for f in folders if str(f.uuid) == choice), None)
            if choice and choice not in LABELS and not destination:
                raise ValidationError("Choose an available destination.")
            scope = destination_scope(choice, request.user, selected, destination)
            if destination and not writable(request.user, selected, destination):
                raise ValidationError("Choose a writable destination within the shared source tree.")
            title = Path(selected.display_name).stem if selected else f"YouTube · {video_id}"
            job = ReelJob.objects.create(
                creator=request.user,
                source=selected,
                source_checksum=selected.checksum if selected else "",
                youtube_id=video_id,
                hint=hint,
                title=title,
                destination=destination,
                auto_folder=destination is None,
                workspace=scope,
                workflow="manual" if creation == "manual" else "",
                manual_format=video_format,
                requested=count,
                topic="" if creation == "manual" else data.get("topic", "").strip()[:500],
                language=language,
                preset=preset,
                template_snapshot=chosen,
            )
            return redirect("reels:detail", job.uuid)
        except ValidationError as exc:
            error = " ".join(exc.messages)
        except ValueError:
            error = "Choose a reel count from 1 to 10."
    for video in files:
        video.in_team = studio_scope(video.folder) == "shared"
        video.shared_scope = ""
        if video.owner_id != request.user.pk:
            root = shared_root(request.user, video)
            video.shared_scope = str(root.uuid) if root else "no-writable-tree"
    destinations = []
    for f in folders:
        ancestors = f.breadcrumbs()
        label = " / ".join(
            [
                f.owner.username if f.owner_id != request.user.pk else "My Files",
                *[p.name for p in ancestors],
            ]
        )
        destinations.append((str(f.uuid), label, " ".join(str(p.uuid) for p in ancestors)))
    archived = request.GET.get("archived") == "1"
    history = batches.owned(request.user, include_shared=True).filter(archived=archived).exclude(state=S.DELETING).order_by("-created")
    tab = request.GET.get("workspace", "")
    if tab == "shared":
        history = history.filter(workspace="shared")
    elif tab == "personal":
        history = history.filter(creator=request.user).exclude(workspace="shared")
    page = Paginator(history, 25).get_page(request.GET.get("page"))
    for job in page:
        job.available_actions = batches.actions(job, request.user)
    return render(
        request,
        "reels/studio.html",
        dict(
            files=files,
            folders=destinations,
            selected=selected,
            mode=mode,
            manual=creation == "manual",
            reel_count=data.get("count", 1 if creation == "manual" else 3),
            jobs=page, archived=archived, tab=tab,
            languages=LANGUAGES,
            catalog=catalog,
            stats=usage_summary(request.user),
            data=data,
            error=error,
        ),
        status=400 if error else 200,
    )


def context(request, job, error=""):
    folder = job.destination
    busy = job.state in (*batches.BUSY, S.CANCELLING, S.DELETING)
    detail = job.detail
    permitted = True
    try:
        require_access(job, destination=not job.auto_folder, actor=request.user)
    except PermissionDenied as exc:
        permitted = False
        detail = str(exc)
    if permitted and job.state in (S.PREPARING, S.RENDERING):
        try:
            detail = json.loads((directory(job) / "progress.json").read_text())
        except (OSError, ValueError):
            pass
    clips = list(job.clips.select_related("output")) if permitted else []
    for c in clips:
        c.output_visible = bool(c.output and can_preview(request.user, c.output))
        c.start_label, c.end_label = clock(c.start), clock(c.end)
        c.length = clock(c.finished_runtime)
        if job.state == S.OFFLINE:
            c.offline_ranges = [(clock(a / 1000), clock(b / 1000)) for a, b in c.kept]
    review = job.analyses.filter(kind="cutcheck",status="review").order_by("-pk").first() if permitted and job.state == S.REVIEW else None
    return dict(
        job=job,
        clips=clips,
        ending_review=bool(review or job.detail.startswith("Review the ending")),
        topic_list_uuid=job.chosen_topics.values_list("scan__uuid", flat=True).first()
        if permitted and job.workflow == "topic_reels" else None,
        previous_batch=job.followup_of and ReelJob.objects.filter(uuid=job.followup_of, creator=request.user).exclude(state=S.DELETING).exists(),
        editor_rows=[
            dict(editor_row(c), frozen=clip_look(c), templateKey="current", soundOverride=c.sound_override,
                 endingAdvice=review.result.get(str(c.number)) if review else None)
            for c in clips
        ]
        if job.state == S.REVIEW
        else [],
        detail=detail,
        busy=busy,
        error=error,
        permitted=permitted,
        preview=job.state == S.REVIEW and permitted,
        picture_controls=not job.style_snapshot,
        catalog=looks(request.user) if job.state == S.REVIEW and permitted else [],
        tracks=TRACKS,
        matrices=MATRICES,
        folder_url=reverse(
            "files:folder" if folder.owner_id == request.user.pk else "sharing:folder", args=[folder.uuid]
        )
        if folder and permitted
        else "",
        stats=usage_summary(request.user),
    )


@login_required
def detail(request, value):
    job = get_object_or_404(batches.owned(request.user, include_shared=True), uuid=value)
    if job.workflow == "topic_scan" and job.state == S.TOPICS:
        return redirect("reels:topic_list", job.uuid)
    job.available_actions = batches.actions(job, request.user)
    return render(request, "reels/detail.html", context(request, job))


@login_required
@require_POST
def approve(request, value):
    job = get_object_or_404(visible_jobs(request.user), uuid=value)
    if job.workflow in ("topic_scan","topic_reels","manual"):
        return redirect("reels:detail", value)
    try:
        with transaction.atomic():
            if not ReelJob.objects.filter(pk=job.pk, state=S.REVIEW, revision=0).update(
                state=S.APPROVED, detail="", updated=timezone.now(), last_editor=request.user
            ):
                return redirect("reels:detail", value)
            require_access(ReelJob.objects.get(pk=job.pk), actor=request.user)
            included = 0
            for c in job.clips.all():
                prefix = f"clip-{c.number}-"
                c.included = prefix + "include" in request.POST
                if c.included:
                    try:
                        c.start = parse_time(request.POST.get(prefix + "start"))
                        c.end = parse_time(request.POST.get(prefix + "end"))
                        c.center = float(request.POST[prefix + "center"])
                        c.cover = float(request.POST[prefix + "cover"])
                        c.effects = {**c.effects,"autoCover":False}
                        c.title = request.POST[prefix + "title"].strip()
                        if not (
                            0 <= c.start < c.end <= job.duration + 0.005
                            and 1 <= c.end - c.start <= 120.01
                            and finished_frames([[round(c.start*1000),round(c.end*1000)]],c.effects) <= 3600
                            and 0 <= c.cover < c.end - c.start - 0.04
                            and 0 <= c.center <= 100
                            and math.isfinite(c.cover)
                            and 0 < len(c.title) <= 100
                        ):
                            raise ValueError
                    except (ValueError, KeyError):
                        raise ValidationError(
                            f"Check reel {c.number}. Set a title, a 1–120 second cut and a cover within that cut."
                        )
                    c.ranges = [[round(c.start*1000),round(c.end*1000)]]
                    included += 1
                c.save()
            job.analyses.create(kind="cutcheck",revision=0,status="pending")
            reel_event(job, "REEL_RENDER_REQUESTED", request.user)
            if not included:
                raise ValidationError("Select at least one reel to export.")
    except ValidationError as exc:
        return render(
            request, "reels/detail.html", context(request, job, " ".join(exc.messages)), status=400
        )
    return redirect("reels:detail", value)


@login_required
@require_POST
def retry(request, value):
    return apply_action(request, value, "retry", S.FAILED)


@login_required
def source_video(request, value):
    job = get_object_or_404(visible_jobs(request.user), uuid=value, state=S.REVIEW)
    require_access(job, actor=request.user)
    try:
        stream = (directory(job) / "sources/video.mp4").open("rb")
    except FileNotFoundError:
        raise Http404
    return stream_video(request, stream)


@login_required
def cover(request, value):
    item = get_object_or_404(File.objects.active(), uuid=value, reel_clip__isnull=False)
    if not can_preview(request.user, item) or item.stored_name != str(item.reel_clip.output_key):
        raise Http404
    from .media import reel_poster
    return reel_poster(item)


def reviewed_job(user, value):
    job = get_object_or_404(visible_jobs(user), uuid=value)
    require_access(job, actor=user)
    return job


@login_required
@never_cache
def picture_analysis(request, value):
    job = reviewed_job(request.user, value)
    if job.state != S.REVIEW or job.style_snapshot:
        raise Http404
    if request.method == "GET":
        if not request.GET.get("id","").isdigit():
            raise Http404
        task = get_object_or_404(job.analyses, kind="picture", pk=request.GET["id"])
    elif request.method == "POST":
        try:
            body = json.loads(request.body)
            ranges = intervals(body["ranges"], round(job.duration*1000))
            height, zoom = body.get("height",1920), body.get("zoom",100)
            if height not in (1360,1920) or type(zoom) not in (int,float) or not 10 <= zoom <= 400:
                raise ValueError
            fmt = manual_format(job.workflow, body.get("manualFormat", job.manual_format))
            if not ranges or (not fmt and sum(b-a for a,b in ranges) > 120000):
                raise ValueError
        except (TypeError, KeyError, ValueError):
            return JsonResponse({"error": "Check the framing and select passages within the recording. Short reels allow up to two minutes."}, status=400)
        params = {"ranges":ranges, "version":PICTURE_VERSION, "height":height, "zoom":zoom}
        if fmt:
            params["video_format"] = fmt
        session = body.get("pictureSession")
        if job.workflow == "manual" and isinstance(session, str) and 1 <= len(session) <= 48:
            params["session"] = session
        with transaction.atomic():
            if not ReelJob.objects.filter(pk=job.pk, state=S.REVIEW).update(revision=F("revision")):
                raise Http404
            task = job.analyses.filter(kind="picture", parameters=params).exclude(status__in=("cancelled","failed")).first()
            if "session" in params:
                # A long recording can otherwise leave many obsolete analyses ahead
                # of the user's finished preview. Keep other collaborators independent.
                job.analyses.filter(kind="picture", status__in=("queued", "running"),
                                    parameters__session=session).exclude(parameters=params).update(status="cancelled")
            if not task:
                task = job.analyses.create(kind="picture", parameters=params, revision=job.revision)
    else:
        return HttpResponse(status=405)
    return JsonResponse({"id":task.pk, "state":task.status, "shots":task.result.get("shots", [])})


@login_required
@require_POST
def transcript_layout(request):
    layout = request.POST.get("layout")
    if layout not in Profile.TranscriptLayout.values:
        return JsonResponse({"error": "Choose a transcript view."}, status=400)
    profile = request.user.profile
    profile.transcript_layout = layout
    profile.save(update_fields=["transcript_layout"])
    return JsonResponse({"layout": layout})


@login_required
@never_cache
def transcript_page(request, value):
    from .transcript_editor import page

    if request.method != "GET":
        return HttpResponse(status=405)
    job = reviewed_job(request.user, value)
    if job.state != S.REVIEW:
        raise Http404
    try:
        return JsonResponse(page(job, request.GET), json_dumps_params={"ensure_ascii": False})
    except (ValueError, OverflowError):
        return JsonResponse({"error": "Choose a valid transcript position."}, status=400)


@login_required
@require_POST
def passage_excerpts(request, value):
    job = reviewed_job(request.user, value)
    if job.state != S.REVIEW:
        raise Http404
    try:
        ranges = intervals(json.loads(request.body)["ranges"], round(job.duration * 1000))
    except (ValueError, TypeError, KeyError):
        return JsonResponse({"error": "Choose valid time ranges within the recording."}, status=400)
    excerpts = [""] * len(ranges)
    doc = topics.ready_document(job)
    if ranges and doc:
        overlaps = Q()
        for start, end in ranges:
            overlaps |= Q(start__lt=end, end__gt=start)
        captions = doc.passages.filter(overlaps).order_by("start", "position").values_list("start", "end", "text")
        i = 0
        for start, end, text in captions.iterator():
            while i < len(ranges) and ranges[i][1] <= start:
                i += 1
            while i < len(ranges) and ranges[i][0] < end:
                excerpts[i] = text[:220]
                i += 1
            if i == len(ranges):
                break
    return JsonResponse({"excerpts": excerpts, "indexed": doc is not None})


def apply_editor_row(job, clip, row, catalog, exporting):
    if not isinstance(row, dict):
        raise ValueError("Invalid reel edit.")
    key = row.get("templateKey", "current")
    if key != "current":
        entry = selected_look(catalog, key)
        if row.get("selectedDesign") is not None and row["selectedDesign"] != entry["design"]:
            raise ValueError(
                "This template changed in the library. Reload the editor before applying it."
            )
        clip.template_snapshot = entry
    elif not clip.template_snapshot and not job.template_snapshot:
        clip.template_snapshot = clip_look(clip)
    if "soundOverride" in row:
        clip.sound_override = (
            None if row["soundOverride"] is None else valid_sound(row["soundOverride"])
        )
    clip.job = job
    read_edit(clip, row, round(job.duration * 1000), exporting)


@login_required
@require_POST
def save_edits(request, value):
    job = reviewed_job(request.user, value)
    try:
        body = json.loads(request.body)
        revision = body["revision"]
        exporting = body["action"] == "render"
        job.manual_format = manual_format(job.workflow, body.get("manualFormat", job.manual_format))
        if type(revision) is not int or body["action"] not in ("draft", "render"):
            raise ValueError("Reload the editor and try again.")
        with transaction.atomic():
            now = timezone.now()
            changed = ReelJob.objects.filter(pk=job.pk, revision=revision, state=S.REVIEW).update(
                updated=now,
                draft_at=now,
                manual_format=job.manual_format,
                last_editor=request.user,
                revision=revision + 1,
                state=S.APPROVED if exporting else S.REVIEW,
                detail="",
            )
            if not changed:
                return JsonResponse(
                    {"error": "A newer version of this draft is available. Reopen it before saving."}, status=409
                )
            require_access(ReelJob.objects.get(pk=job.pk), actor=request.user)
            clips = list(job.clips.all())
            rows = body["clips"]
            if not isinstance(rows, list) or [r["number"] for r in rows] != [c.number for c in clips]:
                raise ValueError("Reload the complete batch before saving.")
            catalog = looks(request.user)
            for clip, row in zip(clips, rows):
                apply_editor_row(job, clip, row, catalog, exporting)
                clip.save()
            job.analyses.filter(kind="preview",status="queued").update(status="cancelled")
            if exporting:
                job.analyses.filter(status="queued").update(status="cancelled")
                confirmed = body.get("reviewedEnding") is True and (job.detail.startswith("Review the ending")
                    or job.analyses.filter(kind="cutcheck",status="review").exists())
                if not confirmed and job.workflow != "manual":
                    job.analyses.create(kind="cutcheck", revision=revision+1,status="pending")
            if exporting and not any(c.included for c in clips):
                raise ValueError("Choose at least one reel to render.")
            reel_event(job, "REEL_RENDER_REQUESTED" if exporting else "REEL_DRAFT_SAVED", request.user)
        return JsonResponse({"revision": revision + 1})
    except ValidationError as exc:
        return JsonResponse({"error": " ".join(exc.messages)}, status=400)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return JsonResponse(
            {"error": str(exc) if type(exc) is ValueError else "Invalid edit settings."}, status=400
        )


@login_required
@require_POST
def topic_cut(request, value):
    job = reviewed_job(request.user, value)
    try:
        body = json.loads(request.body)
        topic = str(body["topic"]).strip()
        a, b = body["scope"]
        target = body["target"]
        number = body["number"]
        revision = body["revision"]
        if (
            any(type(n) is not int for n in (a, b, target, number, revision))
            or not 0 <= a < b <= round(job.duration * 1000)
            or not 1000 <= target <= 120000
            or not 0 < len(topic) <= 500
            or not job.clips.filter(number=number).exists()
        ):
            raise ValueError
        with transaction.atomic():
            if not ReelJob.objects.filter(pk=job.pk, state=S.REVIEW, revision=revision).update(
                revision=revision
            ):
                return JsonResponse({"error": "Reopen this batch to use its latest revision."}, status=409)
            require_access(ReelJob.objects.get(pk=job.pk), actor=request.user)
            baseline = body.get("baseline")
            if baseline is not None:
                intervals(baseline, round(job.duration * 1000))
            params = dict(
                topic=topic,
                lookup=" ".join(topic.casefold().split()),
                search_version=topics.SEARCH_VERSION,
                model=topics.llm_model(),
                scope=[a, b],
                target=target,
                number=number,
                baseline=baseline,
            )
            active = job.analyses.filter(kind="topic", status__in=["queued", "running"]).first()
            cached = topics.equivalent_tasks(job, params).first()
            if cached:
                if (
                    cached.job_id == job.pk
                    and cached.revision == revision
                    and cached.parameters == params
                    and not job.analyses.filter(
                        kind="topic", pk__gt=cached.pk, parameters__number=number
                    ).exists()
                ):
                    task = cached
                else:
                    task = job.analyses.create(
                        kind="topic",
                        revision=revision,
                        parameters=params,
                        status="done",
                        result=cached.result,
                    )
            elif active:
                if active.revision != revision or any(
                    active.parameters.get(k) != v for k, v in params.items() if k != "lookup"
                ):
                    return JsonResponse(
                        {"error": "A different topic suggestion is in progress for this batch."}, status=409
                    )
                task = active
            else:
                doc = topics.ready_document(job)
                picks = (
                    topics.preview_matches(
                        doc, *topics.anchors(doc, [a, b], [topic]), target, [a, b]
                    )
                    if doc
                    else []
                )
                task = job.analyses.create(
                    kind="topic",
                    revision=revision,
                    parameters=params,
                    result={
                        "passages": picks,
                        "message": "Looking for relevant speech in the indexed transcript…"
                        if doc
                        else "Preparing the recording transcript…",
                    },
                )
        return JsonResponse(
            {
                "id": task.pk,
                "task": {
                    "id": task.pk,
                    "kind": task.kind,
                    "revision": task.revision,
                    "parameters": task.parameters,
                    "status": task.status,
                    "result": task.result,
                },
            },
            status=200 if task.status == "done" else 202,
        )
    except (ValueError, TypeError, KeyError):
        return JsonResponse(
            {"error": "Choose a topic, a source range and a target of 1–120 seconds."}, status=400
        )


@login_required
@require_POST
def extend_topic(request, value):
    job = reviewed_job(request.user, value)
    duration = round(job.duration * 1000)
    try:
        body = json.loads(request.body)
        revision = body["revision"]
        if type(revision) is not int or type(body["search"]) is not int:
            raise ValueError("Reload the search results.")
        search = get_object_or_404(job.analyses, kind="topic", pk=body["search"])
        seeds = intervals(body["seeds"], duration)
        baseline = intervals(body["baseline"], duration)
        lo, hi = search.parameters["scope"]
        if not seeds or any(a < lo or b > hi for a, b in seeds):
            raise ValueError("Select passages within the original search range.")
        if type(body["whole"]) is not bool:
            raise ValueError("Choose the search range.")
        base = merged_ranges(baseline + seeds)
        intervals(base, duration)
        effects = validate_effects(body["effects"], baseline)
        timing = {k: effects[k] for k in ("join", "joins", "speechTail", "fadeOut")}
        if sum(b - a for a, b in base) > 120000 or finished_frames(base, timing) >= 1800:
            raise ValueError("Your reel with these matches already reaches the one-minute target.")
        params = dict(
            search=search.pk,
            number=search.parameters["number"],
            topic=search.parameters["topic"],
            scope=[0, duration] if body["whole"] else [lo, hi],
            baseline=baseline,
            seeds=seeds,
            timing=timing,
        )
        with transaction.atomic():
            if not ReelJob.objects.filter(
                pk=job.pk, state=S.REVIEW, revision=revision, archived=False
            ).update(revision=revision):
                return JsonResponse({"error": "Reopen the current draft before extending it."}, status=409)
            tasks = job.analyses.filter(kind="extension", revision=revision)
            task = (
                tasks.filter(parameters=params, status__in=["queued", "running", "done"])
                .order_by("-pk")
                .first()
            )
            if not task:
                task = tasks.create(
                    job=job,
                    kind="extension",
                    revision=revision,
                    parameters=params,
                    result={"message": "Looking for context around your selected passages…"},
                )
        return JsonResponse(
            {
                "task": dict(
                    id=task.pk,
                    kind=task.kind,
                    status=task.status,
                    revision=revision,
                    parameters=params,
                    result=task.result,
                )
            },
            status=200 if task.status == "done" else 202,
        )
    except (ValueError, KeyError, TypeError) as exc:
        return JsonResponse(
            {"error": str(exc) if type(exc) is ValueError else "Check the selected passages and timings."},
            status=400,
        )


@login_required
def editor_status(request, value):
    job = reviewed_job(request.user, value)
    if job.state != S.REVIEW:
        return JsonResponse({"state": job.state})
    work = directory(job)
    try:
        overview = json.loads((work / "timeline.json").read_text())
    except (OSError, ValueError):
        overview = {}
    fields = ("id", "kind", "status", "revision", "result", "parameters")
    tasks = list(
        job.analyses.filter(kind__in=["initial", "topic"])
        .order_by("-pk")
        .values(*fields)[:12]
    )
    tasks.extend(job.analyses.filter(kind="extension", revision=job.revision).order_by("-pk").values(*fields)[:12])
    return JsonResponse(dict(state=job.state, revision=job.revision, overview=overview, tasks=tasks))


@login_required
def filmstrip(request, value):
    job = reviewed_job(request.user, value)
    path = directory(job) / "strip.jpg"
    if job.state != S.REVIEW or not path.is_file():
        raise Http404
    return FileResponse(
        path.open("rb"), content_type="image/jpeg", headers={"Cache-Control": "private, no-cache"}
    )


@login_required
@require_POST
def restore(request, value):
    return apply_action(request, value, "restore", S.OFFLINE)


@login_required
@never_cache
@require_GET
def batch_status(request):
    try:
        keys = [uuid.UUID(key) for key in request.GET.getlist("id")]
        if not 1 <= len(keys) <= 25:
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "Choose 1–25 batches."}, status=400)
    rows = []
    for job in batches.owned(request.user, include_shared=True).filter(uuid__in=keys).exclude(state=S.DELETING):
        progress = job.detail
        if job.state in (S.PREPARING, S.RENDERING):
            try:
                require_access(job, destination=not job.auto_folder, actor=request.user)
                progress = json.loads((directory(job) / "progress.json").read_text())
            except PermissionDenied as exc:
                progress = str(exc)
            except (OSError, ValueError):
                pass
        rows.append(dict(
            id=str(job.uuid), title=job.title, state=job.state, archived=job.archived, revision=job.revision,
            label=job.status_label,
            detail=progress, actions=batches.actions(job, request.user),
        ))
    return JsonResponse({"batches": rows})


def apply_action(request, value, action, expected):
    try:
        job = batches.change(request.user, value, action, expected)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("reels:detail", value)
    if action in ("delete", "archive", "unarchive"):
        messages.success(request, {"delete": "Draft removed.", "archive": "Batch archived.", "unarchive": "Batch restored to history."}[action])
        return redirect("reels:studio")
    return redirect("reels:detail", job.uuid)


@login_required
@never_cache
def batch_action(request, value):
    job = get_object_or_404(batches.owned(request.user, include_shared=True), uuid=value)
    data = request.POST if request.method == "POST" else request.GET
    action = data.get("action")
    if request.method == "POST" and action != "more":
        if action == "delete" and data.get("confirm") != "yes":
            return HttpResponse("Confirm draft deletion.", status=400)
        return apply_action(request, value, action, data.get("state"))
    if action not in ("more", "delete") or request.method not in ("GET", "POST"):
        raise Http404
    error = ""
    source = None
    try:
        if request.method == "POST":
            child = batches.start_followup(request.user, value, data)
            return redirect("reels:detail", child.uuid)
        if action not in batches.actions(job, request.user):
            raise ValidationError("This action is unavailable in the current batch state.")
        if action == "more":
            source = batches.original_recording(job)
    except (ValidationError, PermissionDenied) as exc:
        error = exc.messages[0] if isinstance(exc, ValidationError) else str(exc)
        if action == "more" and action in batches.actions(job, request.user):
            try:
                source = batches.original_recording(job)
            except PermissionDenied:
                pass
    return render(request, "reels/batch_action.html", dict(
        job=job, action=action, source=source, error=error,
        submission=data.get("submission") or uuid.uuid4(), count=data.get("count", job.requested),
        topic=data.get("topic", job.topic), blocked=action not in batches.actions(job, request.user) or (action == "more" and source is None),
    ), status=400 if error else 200)

@login_required
@never_cache
def finished_preview(request,value):
    job = reviewed_job(request.user,value)
    if job.state != S.REVIEW: raise Http404
    if request.method == "POST":
        try:
            body = json.loads(request.body)
            number,revision = int(body["number"]),int(body["revision"])
            if revision != job.revision: return JsonResponse({"error":"This draft changed. Reopen it before previewing."},status=409)
            clip = get_object_or_404(job.clips,number=number)
            job.manual_format = manual_format(job.workflow, body.get("manualFormat", job.manual_format))
            params = {"number": number, "picture_version": PICTURE_VERSION, "video_format": job.manual_format}
            if "proposal" in body:
                # Validate the unsaved editor settings on this in-memory clip only.
                apply_editor_row(job, clip, body["proposal"], looks(request.user), False)
                params["proposal"] = render_options(job, [clip])["clips"][0]
            duration = clip.finished_runtime if job.workflow == "topic_reels" else clip.runtime
            if duration < 1 or (not job.manual_format and duration > 120):
                raise ValueError
            with transaction.atomic():
                if not ReelJob.objects.filter(pk=job.pk, revision=revision, state=S.REVIEW).update(revision=revision):
                    return JsonResponse({"error": "Reopen the current draft before previewing."}, status=409)
                task = job.analyses.filter(kind="preview", revision=revision, parameters=params).exclude(status__in=("failed","cancelled")).first()
                if not task:
                    task = job.analyses.create(kind="preview", revision=revision, parameters=params)
            return JsonResponse({"id":task.pk})
        except ValidationError as exc:
            return JsonResponse({"error": " ".join(exc.messages)},status=400)
        except (TypeError,ValueError,KeyError,OverflowError):
            return JsonResponse({"error": "Check your video settings and select at least one second. Short reels allow up to 120 seconds."}, status=400)
    if request.method != "GET" or not request.GET.get("id","").isdigit(): raise Http404
    task = get_object_or_404(job.analyses,pk=request.GET["id"],revision=job.revision,kind="preview")
    if request.GET.get("status"):
        message = task.result.get("message", "")
        if task.parameters.get("video_format") and task.status == "running":
            try:
                message = json.loads((directory(job) / f"preview-{task.pk}.progress.json").read_text())
            except (ValueError, OSError):
                pass
        return JsonResponse({"state": task.status, "voiceGain": task.result.get("voiceGain", 0), "message": message})
    if task.status!="done": raise Http404
    try: return stream_video(request,(directory(job)/f"preview-{task.pk}.mp4").open("rb"))
    except FileNotFoundError: raise Http404

@login_required
def open_workspace(request, scope):
    if scope not in LABELS:
        raise Http404
    folder = workspace_root(request.user, scope)
    return redirect("files:folder" if folder.owner_id == request.user.pk else "sharing:folder", folder.uuid)


@login_required
@require_POST
def share_batch(request, value):
    from apps.files.services.file_operations import move
    from .access import default_destination
    try:
        with transaction.atomic():
            job = batches.locked_job(request.user, value)
            if job.workspace == "shared":
                return redirect("reels:detail", value)
            if job.state not in (S.REVIEW, S.SAVED, S.OFFLINE, S.TOPICS, S.FAILED):
                raise ValidationError("Wait for processing to finish before moving this project.")
            require_access(job, destination=not job.auto_folder, actor=request.user)
            scope = destination_scope("shared", request.user, job.source)
            folder = default_destination(request.user, job.source, job.title, job.youtube_id, workspace=scope)
            if job.manual_format and job.state == S.SAVED:
                from .access import long_destination
                folder = long_destination(request.user, job.source, folder)
            for clip in job.clips.select_related("output"):
                if clip.output_id:
                    if clip.output.owner_id != request.user.pk or clip.output.is_deleted:
                        raise ValidationError("Only the owner of every saved reel can move this project.")
                    move(clip.output, folder, request.user, keep_both=True)
            job.workspace, job.destination, job.auto_folder = scope, folder, False
            job.revision += 1
            job.last_editor = request.user
            job.save(update_fields=["workspace", "destination", "auto_folder", "revision", "last_editor", "updated"])
        messages.success(request, "Moved the project and its saved reels to Shared Reels.")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect("reels:detail", value)
