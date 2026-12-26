"""Batch lifecycle actions and recording-version history."""

import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .access import require_access, writable
from .workspaces import visible_jobs
from .effects import merged_ranges
from .models import ReelAnalysis, ReelClip, ReelJob

S = ReelJob.State
BUSY = (S.QUEUED, S.PREPARING, S.APPROVED, S.RENDERING)
FOLLOWABLE = (S.REVIEW, S.OFFLINE, S.SAVED, S.FAILED, S.EXPIRED, S.CANCELLED, S.EMPTY)


def owned(user, *, include_shared=False):
    return (
        (visible_jobs(user) if include_shared else ReelJob.objects.filter(creator=user))
        .select_related("creator", "source", "destination", "last_editor")
        .annotate(
            has_exports=Exists(
                ReelClip.objects.filter(job_id=OuterRef("pk")).filter(
                    Q(saved_at__isnull=False) | Q(output_id__isnull=False)
                )
            ),
        )
    )


def actions(job, actor=None):
    if actor and actor.pk != job.creator_id:
        return ["restore"] if job.state == S.OFFLINE and not job.archived else []
    if job.archived:
        return ["unarchive"]
    state = job.state
    result = []
    if job.workflow == "topic_scan":
        if state in BUSY:
            return ["cancel"]
        return ["retry", "delete"] if state == S.FAILED else ["delete"] if state in (S.TOPICS, S.CANCELLED, S.EXPIRED) else []
    if state in BUSY:
        result.append("cancel")
    if state == S.APPROVED and not (job.has_exports or job.style_snapshot or job.work_phase == "export"):
        result.append("draft")
    if state == S.FAILED:
        result.append("retry")
    if state == S.OFFLINE:
        result.append("restore")
    if state in FOLLOWABLE:
        result.extend(["more", "archive" if job.has_exports or state == S.SAVED else "delete"])
    return result


def distinct_plans(plans, reserved, duration, count):
    intervals = list(reserved)
    accepted = []
    for plan in plans:
        a, b = round(plan["start"] * 1000), round(plan["end"] * 1000)
        if not 0 <= a < b <= round(duration * 1000) or any(x < b and a < y for x, y in intervals):
            continue
        intervals.append((a, b))
        accepted.append(plan)
        if len(accepted) == count:
            break
    return accepted


def used_ranges(user, recording):
    related = ReelJob.objects.filter(creator=user, manual_format="")
    if recording.youtube_id:
        related = related.filter(youtube_id=recording.youtube_id)
        if recording.media_digest:
            related = related.filter(Q(media_digest=recording.media_digest) | Q(media_digest=""))
    else:
        related = related.filter(source_id=recording.source_id, source_checksum=recording.source_checksum)
    ranges = list(recording.excluded_ranges)
    # The initial editor has placeholder slots until analysis completes. Only real
    # proposals, saved edit decisions and published cuts reserve time.
    for clip in ReelClip.objects.filter(job__in=related, included=True).filter(
        Q(saved_at__isnull=False) | Q(job__draft_at__isnull=False) | Q(job__state=S.SAVED)
    ):
        ranges.extend(clip.kept)
    for kind, result in ReelAnalysis.objects.filter(
        job__in=related, kind__in=("initial", "more", "topic"), status="done"
    ).values_list("kind", "result"):
        if kind == "topic":
            ranges.extend((p["start"], p["end"]) for p in result.get("passages", []))
        else:
            ranges.extend((round(p["start"] * 1000), round(p["end"] * 1000)) for p in result.get("clips", []))
    return merged_ranges(ranges)


def original_recording(job):
    require_access(job, destination=not job.auto_folder)
    if not job.style_snapshot:
        return job
    from .styles import original_for, sources

    try:
        item, _, base = sources(job.creator, job.source.uuid)
    except Http404:
        raise PermissionDenied("The original recording is unavailable.")
    original = original_for(job.creator, item, base)
    if not original:
        raise PermissionDenied("The original recording is unavailable.")
    return original.job


def locked_job(user, value, *, include_shared=False):
    # Take SQLite's write lock before reading the state or export ledger.
    qs = owned(user, include_shared=include_shared).filter(uuid=value)
    if not qs.update(state=F("state")):
        raise Http404
    return qs.get()


@transaction.atomic
def start_followup(user, value, data):
    parent = locked_job(user, value)
    try:
        token = uuid.UUID(data.get("submission", ""))
        count = int(data.get("count", ""))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Reopen the form and choose a clip count from 1 to 10.")
    topic = data.get("topic", "").strip()
    if token.version != 4 or not 1 <= count <= 10 or len(topic) > 500:
        raise ValidationError("Choose 1–10 clips and a topic of up to 500 characters.")
    existing = ReelJob.objects.filter(uuid=token).first()
    if existing:
        if existing.creator_id == user.pk and existing.followup_of == parent.uuid:
            return existing
        raise ValidationError("Reopen the form and submit again.")
    if "more" not in actions(parent):
        raise ValidationError("This batch has changed. Reopen it to see its available actions.")
    source = original_recording(parent)
    if not parent.auto_folder and not writable(user, source.source, parent.destination):
        raise PermissionDenied("The destination is no longer available for this recording.")
    if source.youtube_id and not source.media_digest and data.get("current_version") != "on":
        raise ValidationError("Confirm the current YouTube version to use timings from this older batch.")
    return ReelJob.objects.create(
        uuid=token,
        creator=user,
        followup_of=parent.uuid,
        source=source.source,
        source_checksum=source.source_checksum,
        youtube_id=source.youtube_id,
        media_digest=source.media_digest,
        title=source.title,
        destination=parent.destination,
        auto_folder=parent.auto_folder,
        workspace=parent.workspace,
        topic=topic,
        requested=count,
        hint=source.hint,
        language=source.language,
        preset=parent.preset,
        template_snapshot=parent.template_snapshot or parent.style_snapshot,
        excluded_ranges=used_ranges(user, source),
    )


@transaction.atomic
def change(user, value, action, expected):
    job = locked_job(user, value, include_shared=action == "restore")
    if job.state != expected or action not in actions(job) or action == "more":
        raise ValidationError("This batch has changed. Check its current status and try again.")
    if action in ("archive", "unarchive"):
        job.archived = action == "archive"
    elif action == "cancel":
        job.state = S.CANCELLING
    elif action == "delete":
        job.state = S.DELETING
    else:
        require_access(job, destination=not job.auto_folder)
        if action == "draft":
            job.state = S.REVIEW
            job.draft_at = timezone.now()
            job.revision += 1
        elif action == "retry":
            rendering = job.work_phase == "export" or (not job.work_phase and job.clips.exists())
            job.state = S.APPROVED if rendering else S.QUEUED
            if rendering:
                from apps.analytics.events import reel_event
                reel_event(job, "REEL_RENDER_REQUESTED", user)
        elif action == "restore":
            job.state = S.QUEUED
    job.detail = ""
    job.save(update_fields=["archived", "state", "draft_at", "revision", "detail", "updated"])
    return job
