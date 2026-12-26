"""Versioned speech index, shared by the backfill worker and Reel Studio."""

import fcntl
import json
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.files.models import File
from apps.files.services.storage import open_file

from .access import EXTENSIONS
from .hindi_speech import UnclearSpeech
from .hindi_speech import validate as validate_hindi
from .models import ChannelUpload, ReelJob, Transcript, TranscriptPassage
from .pipeline import SPEECH_PENDING, save, words
from .speech_search import index_sounds

log = logging.getLogger("filebox")
VERSION = "v1"


def library():
    root = settings.REEL_WORK_ROOT.parent / "transcripts"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def private_document(owner_id, video_id, digest, language, title):
    key = f"{VERSION}/youtube/{owner_id}/{video_id}/{digest or 'lookup'}/{language}"
    return Transcript.objects.defer("segments", "captions").get_or_create(
        key=key,
        defaults=dict(
            owner_id=owner_id, youtube_id=video_id, digest=digest, language=language, title=title
        ),
    )[0]


def document(source=None, job=None, language="auto"):
    if source:
        key = f"{VERSION}/file/{source.uuid}/{source.checksum}/{language}"
        return Transcript.objects.defer("segments", "captions").get_or_create(
            key=key,
            defaults=dict(
                source=source, title=source.display_name, digest=source.checksum, language=language
            ),
        )[0]
    if not job.youtube_id or not job.media_digest:
        return None
    return private_document(job.creator_id, job.youtube_id, job.media_digest, language, job.title)


def private_media(doc):
    return library() / f"yt-{doc.owner_id}-{doc.youtube_id}-{doc.digest}.mp4"


def prepare_selection(job, work):
    """Enqueue the complete index, retaining the source past scratch cleanup."""
    doc = document(job=job, language=job.language)
    if not doc:
        return
    try:
        os.link(work / "sources/video.mp4", private_media(doc))
    except FileExistsError:
        pass
    if doc.status == "ready":
        copy_speech(doc, work)


def retain_selection(job, work):
    """The indexer may be busy until after rendering removes the batch directory."""
    partial = work / "selection-speech.json"
    if not partial.is_file():
        return
    doc = document(job=job, language=job.language)
    if not doc or doc.status in ("ready", "silent", "changed"):
        return
    try:
        os.link(partial, library() / f".repair-{doc.pk}.json")
    except FileExistsError:
        return
    # A new selection pass supplies evidence that an earlier failed index lacked.
    Transcript.objects.filter(pk=doc.pk, status="failed").update(status="queued", retry_at=None)


def publish(doc, data):
    duration = data["duration"]
    if data["provenance"] == "whisper-hi-stable":
        validate_hindi(data["segments"], duration=duration)
        validate_hindi(data["phrases"], duration=duration)
        if not data["phrases"]:
            raise UnclearSpeech("There are no verified passages to publish.")
    rows = []
    for start, end, text in data["phrases"]:
        a, b = max(0, round(start * 1000)), min(round(duration * 1000), round(end * 1000))
        if b - a >= 40 and text.strip():
            rows.append((a, b, text.strip()))
    tail = []
    passages = []
    for pos in reversed(range(len(rows))):
        a, b, text = rows[pos]
        tokens = words(text)
        passages.append(
            TranscriptPassage(
                transcript=doc,
                position=pos,
                start=a,
                end=b,
                text=text,
                searchable=" ".join(tokens + tail),
                prefix_length=len(" ".join(tokens)),
            )
        )
        tail = (tokens + tail)[:24]
    with transaction.atomic():
        doc.passages.all().delete()
        stored = TranscriptPassage.objects.bulk_create(reversed(passages), batch_size=100)
        index_sounds(stored)
        Transcript.objects.filter(pk=doc.pk).update(
            duration=duration,
            segments=data["segments"],
            captions=data.get("captions"),
            provenance=data["provenance"],
            status="ready" if rows else "silent",
            retry_at=None,
            attempts=0,
        )
        if doc.youtube_id and rows:
            ChannelUpload.objects.filter(
                state="processing", detail=SPEECH_PENDING, job__state="queued",
                job__youtube_id=doc.youtube_id, job__creator_id=doc.owner_id,
                job__media_digest=doc.digest, job__language=doc.language,
            ).update(next_attempt=timezone.now())


def index(doc, work=None):
    root = library()
    # A fixed set of lock files serializes the same recording across the two workers.
    with (root / f".index-{doc.pk % 127}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc.refresh_from_db()
        if doc.status in ("ready", "silent", "changed"):
            return
        if doc.source_id and (doc.source.is_deleted or doc.source.checksum != doc.digest):
            return
        Transcript.objects.filter(pk=doc.pk).update(status="indexing")
        if work is None:
            jobs = ReelJob.objects.filter(language=doc.language)
            jobs = (
                jobs.filter(source_id=doc.source_id, source_checksum=doc.digest)
                if doc.source_id
                else jobs.filter(
                    creator_id=doc.owner_id, youtube_id=doc.youtube_id, media_digest=doc.digest
                )
            )
            folders = [
                settings.REEL_WORK_ROOT / str(value)
                for value in jobs.order_by("-pk").values_list("uuid", flat=True)
            ]
            work = next((p for p in folders if (p / "transcript.json").is_file()), None)
            if not work:
                work = next((p for p in folders if (p / "sources/video.mp4").is_file()), None)
        for old in root.glob(f".speech-{doc.pk}-*"):
            if old.is_dir():
                shutil.rmtree(old)
        with tempfile.TemporaryDirectory(dir=root, prefix=f".speech-{doc.pk}-") as temp:
            stage = Path(temp)
            options = {"language": doc.language, "lookup": bool(doc.youtube_id and not doc.digest)}
            media = work / "sources/video.mp4" if work else None
            if work:
                if doc.youtube_id:
                    # A legacy scratch transcript may have come from a translated track
                    # or an incorrect language guess. Build a missing index from the source.
                    meta_file = work / "meta.json"
                    meta = json.loads(meta_file.read_text()) if meta_file.is_file() else {}
                    options["audio_language"] = meta.get("audio_language")
                    cached = []
                    # Only trust a complete, quality-checked local pass from this
                    # exact media version. Partial selection files never enter search.
                    method = work / "speech-method.json"
                    if (meta.get("digest") == doc.digest and method.is_file()
                            and json.loads(method.read_text()).get("provenance") == "whisper-hi-stable"
                            and (work / "transcript.json").is_file()):
                        cached.extend([method, work / "transcript.json"])
                    elif (doc.digest and meta.get("digest") == doc.digest and
                          (work / "selection-speech.json").is_file()):
                        options["selection_digest"] = doc.digest
                        cached.append(work / "selection-speech.json")
                    if meta.get("caption_language") and meta["caption_language"] == options["audio_language"]:
                        cached.append(work / "captions.json3")
                else:
                    cached = [work / "transcript.json", *work.glob("*.json3")]
                for p in cached:
                    if p.is_file():
                        shutil.copyfile(p, stage / p.name)
            if media and media.is_file():
                options["media"] = str(media)
                if not doc.source_id and doc.digest:
                    path = private_media(doc)
                    try:
                        os.link(media, path)
                    except FileExistsError:
                        pass
                    # Rendering can remove the job directory while ASR is waiting.
                    options["media"] = str(path)
            elif doc.source_id:
                with open_file(doc.source) as raw:
                    options["source"] = raw.name
            elif private_media(doc).is_file():
                options["media"] = str(private_media(doc))
            else:
                options.update(
                    youtube=doc.youtube_id,
                    digest=doc.digest,
                    title=doc.title,
                    max_bytes=settings.FILEBOX_MAX_UPLOAD_BYTES,
                )
            if doc.youtube_id and "media" in options:
                options["replay_id"] = doc.youtube_id
                repair = root / f".repair-{doc.pk}.json"
                if doc.digest and not cached_speech(stage) and repair.is_file():
                    shutil.copyfile(repair, stage / "selection-speech.json")
                    options["selection_digest"] = doc.digest
            (stage / "options.json").write_text(json.dumps(options))
            subprocess.run(
                [
                    settings.REEL_STUDIO_ROOT / ".venv/bin/python",
                    Path(__file__).with_name("engine.py"),
                    "index",
                    stage,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=21600,
                check=True,
            )
            data = json.loads((stage / "indexed.json").read_text())
            if data.get("quality_error"):
                Transcript.objects.filter(pk=doc.pk).update(status="failed", retry_at=timezone.now()+timedelta(hours=1))
                raise UnclearSpeech(data["quality_error"])
            if data.get("changed"):
                Transcript.objects.filter(pk=doc.pk).update(status="changed", retry_at=None)
                return
            with transaction.atomic():
                target = doc
                if options["lookup"]:
                    target = private_document(
                        doc.owner_id, doc.youtube_id, data["media_digest"], doc.language, doc.title
                    )
                    # Keep a newly fetched version separate from unverified historical edit timings.
                    ReelJob.objects.filter(
                        creator_id=doc.owner_id,
                        youtube_id=doc.youtube_id,
                        media_digest="",
                        indexed_youtube_digest="",
                    ).update(indexed_youtube_digest=target.digest)
                if options.get("youtube") or options["lookup"]:
                    try:
                        os.link(options.get("media") or stage / "sources/video.mp4", private_media(target))
                    except FileExistsError:
                        pass
                if target.status not in ("ready", "silent"):
                    publish(target, data)
                if target.pk != doc.pk:
                    doc.delete()


def reuse(job, work):
    doc = document(job.source, job, job.language)
    if doc is None:
        return
    index(doc, work)
    doc.refresh_from_db()
    if doc.status == "silent":
        raise ValueError("No speech detected in this recording.")
    if doc.status != "ready":
        raise ValueError("The recording changed before it could be indexed.")
    copy_speech(doc, work)


def copy_speech(doc, work):
    save(work / "transcript.json", doc.segments)
    if doc.captions is not None:
        save(work / "captions.json3", doc.captions)
    else:
        (work / "captions.json3").unlink(missing_ok=True)


def recover_indexes():
    root = library()
    for pk in Transcript.objects.filter(status="indexing").values_list("pk", flat=True):
        with (root / f".index-{pk % 127}.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            Transcript.objects.filter(pk=pk, status="indexing").update(status="queued")
            for old in root.glob(f".speech-{pk}-*"):
                if old.is_dir():
                    shutil.rmtree(old)


def discover():
    Transcript.objects.filter(source__isnull=False).exclude(digest=F("source__checksum")).delete()
    for job in ReelJob.objects.filter(
        source__is_deleted=False, source_checksum=F("source__checksum")
    ).order_by("-pk"):
        if (settings.REEL_WORK_ROOT / str(job.uuid) / "transcript.json").is_file():
            document(job.source, job, job.language)
    videos = File.objects.active().filter(
        Q(extension__in=EXTENSIONS) | Q(mime_type__startswith="video/"), owner__is_active=True
    )
    from django.db.models import Exists, OuterRef

    known = Transcript.objects.filter(
        source_id=OuterRef("pk"), digest=OuterRef("checksum"), key__startswith=VERSION + "/"
    )
    for source in videos.annotate(indexed=Exists(known)).filter(indexed=False)[:100]:
        document(source)
    for job in (
        ReelJob.objects.filter(creator__is_active=True)
        .exclude(youtube_id="")
        .exclude(media_digest="")
        .order_by("-pk")
    ):
        document(job=job, language=job.language)
    legacy = ReelJob.objects.filter(
        creator__is_active=True, media_digest="", state__in=("saved", "review", "offline", "expired")
    ).exclude(youtube_id="")
    for job in legacy:
        private_document(
            job.creator_id, job.youtube_id, job.indexed_youtube_digest, job.language, job.title
        )
    # Remove an obsolete private import after its last owning batch has been deleted.
    for doc in Transcript.objects.exclude(youtube_id="").only("id", "owner_id", "youtube_id", "digest"):
        versions = Q(media_digest=doc.digest)
        if doc.digest:
            versions |= Q(indexed_youtube_digest=doc.digest)
        if not ReelJob.objects.filter(
            versions, creator_id=doc.owner_id, youtube_id=doc.youtube_id
        ).exists():
            doc.delete()
    for path in library().glob(".repair-*.json"):
        pk = path.stem.removeprefix(".repair-")
        if pk.isdecimal() and not Transcript.objects.filter(
            pk=pk, status__in=("queued", "indexing", "failed")
        ).exists():
            path.unlink(missing_ok=True)


def cached_speech(work):
    return any((work / name).is_file() for name in
               ("transcript.json", "captions.json3", "selection-speech.json"))


def next_document():
    ready = (
        Transcript.objects.filter(status__in=("queued", "failed", "indexing"))
        .filter(Q(retry_at=None) | Q(retry_at__lte=timezone.now()))
        .filter(
            Q(source__isnull=True)
            | Q(source__is_deleted=False, source__checksum=F("digest"), source__owner__is_active=True)
        )
    )
    # Don't race the selection pass or take the media lock ahead of its render.
    # As soon as verified text exists, the indexer can publish it without ASR.
    priority = Q()
    busy = False
    for job in ReelJob.objects.filter(
        channel_upload__isnull=False, state__in=["preparing", "approved", "rendering"]
    ):
        busy = True
        work = settings.REEL_WORK_ROOT / str(job.uuid)
        if job.media_digest and cached_speech(work):
            priority |= Q(owner_id=job.creator_id, youtube_id=job.youtube_id,
                          digest=job.media_digest, language=job.language)
    if busy:
        if not priority:
            return False
        ready = ready.filter(priority)
    doc = ready.order_by("attempts", F("source_id").desc(nulls_last=True), "pk").first()
    if not doc:
        return False
    try:
        index(doc)
    except Exception:
        log.exception("Transcript indexing failed for %s", doc.pk)
        Transcript.objects.filter(pk=doc.pk).exclude(status__in=("ready", "silent")).update(
            status="failed",
            attempts=F("attempts") + 1,
            retry_at=timezone.now() + timedelta(minutes=min(1440, 5 * 2 ** min(9, doc.attempts))),
        )
    return True
