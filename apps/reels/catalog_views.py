import uuid

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from apps.files.services.storage import usage_summary

from .access import (
    LANGUAGES,
    PRESETS,
    default_destination,
    destination_choices,
    require_access,
    writable,
    youtube_recording,
)
from .design import layout
from .effects import finished_frames, new_effects
from .models import ReelClip, ReelJob, ReelTopic, Transcript, YouTubeRecording
from .workspaces import LABELS, destination_scope, visible_jobs
from .styles import looks, selected_look

S = ReelJob.State


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def start(request):
    parent = None
    key = request.GET.get("batch") or request.POST.get("batch")
    if key:
        try:
            parent = get_object_or_404(visible_jobs(request.user), uuid=key, source=None)
        except ValidationError:
            raise Http404
        if not parent.youtube_id:
            raise Http404
        require_access(parent, destination=False, actor=request.user)
    form = request.POST
    workspace = form.get("workspace") or (parent.workspace if parent else "")
    error = ""
    if request.method == "POST":
        try:
            video = parent.youtube_id if parent else youtube_recording(form.get("url", ""))[0]
            lang = form.get("language", "default")
            if lang not in (*LANGUAGES, "default"):
                raise ValueError("Choose a recording language.")
            scope = destination_scope(workspace, request.user)
            history = ReelJob.objects.filter(creator=request.user, youtube_id=video).exclude(
                media_digest=""
            )
            recording = parent or history.order_by("-updated").first()
            digest = (recording.media_digest or recording.indexed_youtube_digest) if recording else ""
            if lang == "default":
                lang = recording.language if recording else "auto"
            with transaction.atomic():
                scans = ReelJob.objects.filter(
                    creator=request.user, workflow="topic_scan", youtube_id=video
                )
                scopes = [scope] if workspace else [scope, ""]
                scans = scans.filter(workspace__in=scopes)
                scans.update(revision=F("revision"))
                compatible = scans.filter(
                    language=lang, archived=False, state__in=(S.QUEUED, S.PREPARING, S.TOPICS, S.FAILED)
                )
                if digest:
                    compatible = compatible.filter(media_digest=digest)
                scan = compatible.order_by("-pk").first()
                if scan is None:
                    scan = ReelJob.objects.create(
                        creator=request.user,
                        youtube_id=video,
                        language=lang,
                        media_digest=digest,
                        title=recording.title if recording else "YouTube · " + video,
                        workspace=scope,
                        workflow="topic_scan",
                        requested=0,
                        auto_folder=True,
                        template_snapshot=recording.template_snapshot if recording else {},
                    )
            return redirect("reels:detail", scan.uuid)
        except (ValidationError, ValueError) as exc:
            error = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
    return render(
        request,
        "reels/topic_start.html",
        {
            "parent": parent,
            "workspace": workspace,
            "languages": LANGUAGES,
            "error": error,
            "url": form.get("url", request.GET.get("url", "")),
            "language": form.get("language", "default"),
            "stats": usage_summary(request.user),
        },
        status=400 if error else 200,
    )


def duration_label(ms):
    seconds = int(ms / 1000 + 0.5)
    return f"{seconds // 60}:{seconds % 60:02d}"


def display_topics(rows):
    for row in rows:
        row.length = duration_label(finished_frames(row.ranges, new_effects()) * 1000 / 30)
        row.times = [(duration_label(a), duration_label(b)) for a, b in row.ranges]
    return rows


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def shortlist(request, value):
    scan = get_object_or_404(
        visible_jobs(request.user), uuid=value, workflow="topic_scan", state=S.TOPICS
    )
    require_access(scan, destination=False, actor=request.user)
    topics = scan.discovered_topics.select_related("batch").all()
    error = ""
    if request.method == "POST":
        ids = request.POST.getlist("topic")
        action = request.POST.get("action")
        try:
            if not ids or any(not s.isascii() or not s.isdecimal() for s in ids):
                raise ValueError("Select at least one available topic.")
            with transaction.atomic():
                if not ReelJob.objects.filter(pk=scan.pk, state=S.TOPICS).update(revision=F("revision")):
                    raise Http404
                if action in ("generate", "edit"):
                    token = uuid.UUID(request.POST.get("submission", ""))
                    if token.version != 4:
                        raise ValueError("Reopen the topic selection.")
                    previous = ReelJob.objects.filter(
                        uuid=token,
                        creator=request.user,
                        workflow="topic_reels",
                        chosen_topics__scan=scan,
                    ).first()
                    if previous:
                        return redirect("reels:detail", previous.uuid)
                    if ReelJob.objects.filter(uuid=token).exists():
                        raise ValueError("This submission has already been used. Review the selection again.")
                chosen = list(topics.filter(batch=None, pk__in=ids))
                if len(chosen) != len(set(ids)):
                    raise ValueError("A topic is already in a batch. Review the current list.")
                if action == "review":
                    topics.filter(batch=None, selected=True).exclude(pk__in=ids).update(selected=False)
                    topics.filter(pk__in=ids).update(selected=True)
                elif action in ("generate", "edit"):
                    catalog = looks(request.user)
                    template = selected_look(catalog, request.POST.get("template", "plain"))
                    key = request.POST.get("destination")
                    dest = next((f for f in destination_choices(request.user) if str(f.uuid) == key), None)
                    scope = destination_scope(key or scan.workspace, request.user, folder=dest)
                    if dest is None:
                        dest = default_destination(request.user, None, scan.title, scan.youtube_id, workspace=scope)
                    if not writable(request.user, None, dest):
                        raise ValueError("Choose a writable folder.")
                    preset = (
                        template["key"]
                        if template["key"] in PRESETS
                        else ("weekly" if layout(template["design"]) == "framed" else "plain")
                    )
                    job = ReelJob.objects.create(
                        uuid=token,
                        creator=request.user,
                        youtube_id=scan.youtube_id,
                        workflow="topic_reels",
                        workspace=scope,
                        media_digest=scan.media_digest,
                        title=scan.title,
                        language=scan.language,
                        duration=scan.duration,
                        destination=dest,
                        template_snapshot=template,
                        preset=preset,
                        requested=len(chosen),
                        draft_at=timezone.now() if action == "edit" else None,
                    )
                    ReelClip.objects.bulk_create(
                        [
                            ReelClip(
                                job=job,
                                number=n,
                                title=t.title,
                                start=t.ranges[0][0] / 1000,
                                end=t.ranges[0][1] / 1000,
                                ranges=t.ranges,
                                excerpt=t.excerpt,
                            )
                            for n, t in enumerate(chosen, 1)
                        ]
                    )
                    topics.filter(pk__in=ids).update(batch=job, selected=False)
                    return redirect("reels:detail", job.uuid)
                else:
                    raise ValueError("Choose a topic action.")
            return render(
                request,
                "reels/topic_review.html",
                {
                    "scan": scan,
                    "channel_name": YouTubeRecording.objects.filter(pk=scan.youtube_id).values_list("channel_name", flat=True).first(),
                    "topics": display_topics(chosen),
                    "catalog": looks(request.user),
                    "template_key": scan.template_snapshot.get("key", "plain"),
                    "folders": destination_choices(request.user),
                    "submission": uuid.uuid4(),
                    "stats": usage_summary(request.user),
                },
            )
        except (ValueError, ValidationError, OverflowError) as exc:
            error = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
    rows = display_topics(list(topics))
    visible_batches = set(visible_jobs(request.user).filter(pk__in=[row.batch_id for row in rows if row.batch_id]).values_list("pk", flat=True))
    for row in rows:
        row.show_batch = row.batch_id in visible_batches
    doc = (
        Transcript.objects.defer("segments", "captions")
        .filter(
            owner=scan.creator,
            youtube_id=scan.youtube_id,
            digest=scan.media_digest,
            language=scan.language,
            status="ready",
        )
        .first()
    )
    return render(
        request,
        "reels/topic_list.html",
        {
            "scan": scan,
            "topics": rows,
            "selected": sum(t.selected and not t.batch_id for t in rows),
            "doc": doc,
            "error": error,
            "stats": usage_summary(request.user),
        },
        status=400 if error else 200,
    )


@login_required
@require_POST
def remember(request, value, topic_id):
    flag = request.POST.get("selected")
    if flag not in ("yes", "no"):
        return JsonResponse({"error": "Invalid selection."}, status=400)
    updated = ReelTopic.objects.filter(
        pk=topic_id,
        scan__uuid=value,
        scan__workflow="topic_scan",
        scan__in=visible_jobs(request.user),
        scan__state=S.TOPICS,
        batch=None,
    ).update(selected=flag == "yes")
    if not updated:
        raise Http404
    return JsonResponse({"selected": flag == "yes"})
