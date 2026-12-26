from collections import OrderedDict
from pathlib import Path
import uuid
import unicodedata

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from apps.files.models import File
from apps.files.services.storage import open_file
from apps.sharing.selectors.shared_items import accessible_ids
from apps.sharing.services.permissions import can_preview, studio_scope
from apps.analytics.events import reel_event
from .access import default_destination, eligible, require_access, writable
from .design import builtin_entry
from .editing import intervals
from .effects import move_cover
from .media import stream_video
from .models import ReelJob, ReelClip, Transcript, TranscriptPassage
from .transcripts import private_media, words
from .speech_search import MAX_WORDS, find_hits, last_passage
from .workspaces import destination_scope, team_jobs, visible_jobs


def visible(user):
    file_ids, _ = accessible_ids(user)
    files = Q(source__is_deleted=False, source__owner__is_active=True, digest=F("source__checksum"))
    shared = team_jobs().filter(creator_id=OuterRef("owner_id"), youtube_id=OuterRef("youtube_id")).filter(
        Q(media_digest=OuterRef("digest")) | Q(indexed_youtube_digest=OuterRef("digest"))
    )
    return (
        Transcript.objects.annotate(from_team=Exists(shared)).filter(
            (files & (Q(source__owner=user) | Q(source_id__in=file_ids)))
            | Q(source__isnull=True, owner=user) | Q(source__isnull=True, from_team=True)
        )
        .select_related("source", "source__owner")
        .defer("segments", "captions")
    )


def can_clip(user, doc):
    return (doc.owner_id == user.pk or getattr(doc, "from_team", False)) if not doc.source_id else eligible(user, doc.source)


def matching_jobs(user, doc):
    qs = visible_jobs(user).filter(state=ReelJob.State.REVIEW, archived=False)
    return (
        qs.filter(source_id=doc.source_id, source_checksum=doc.digest)
        if doc.source_id
        else qs.filter(source=None, youtube_id=doc.youtube_id, media_digest=doc.digest)
    )


def clock(ms):
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


def highlighted(text, occurrences):
    """Mark each matching word in the original, escaped passage."""
    if not occurrences:
        return text
    marked = {i for hit in occurrences for i in range(hit.offset, hit.offset + hit.length)}
    parts = []
    offset = 0
    index = 0
    i = 0
    while i < len(text):
        if unicodedata.category(text[i])[0] not in "LNM":
            i += 1
            continue
        start = i
        while i < len(text) and unicodedata.category(text[i])[0] in "LNM":
            i += 1
        if index in marked:
            parts.append((text[offset:start], format_html("<mark>{}</mark>", text[start:i])))
            offset = i
        index += 1
    parts.append((text[offset:], ""))
    return format_html_join("", "{}{}", parts)


@login_required
@never_cache
@require_safe
def search(request):
    user = request.user
    query = request.GET.get("q", "").strip()[:240]
    tokens = words(query)
    docs = visible(user)
    file = None
    if request.GET.get("source"):
        try:
            file = get_object_or_404(File.objects.active(), uuid=request.GET["source"])
        except ValidationError:
            raise Http404
        if not can_preview(user, file):
            raise Http404
        docs = docs.filter(source=file)
    selected = (
        get_object_or_404(docs, pk=request.GET["recording"])
        if request.GET.get("recording", "").isdigit()
        else None
    )
    if selected:
        docs = docs.filter(pk=selected.pk)
    rows = TranscriptPassage.objects.filter(transcript__in=docs.filter(status="ready")).prefetch_related(
        Prefetch("transcript", queryset=docs)
    )
    exact = request.GET.get("exact") == "1"
    matches = {}
    if query:
        for hit in find_hits(rows, tokens, exact=exact):
            matches.setdefault(hit.pk, []).append(hit)
        # One selectable passage per caption, even if a word occurs repeatedly.
        page = Paginator(list(matches), 30).get_page(request.GET.get("page"))
        by_pk = rows.in_bulk(page.object_list)
        passages = [by_pk[pk] for pk in page if pk in by_pk]
    else:
        browse = rows.order_by("transcript_id", "position") if file or selected else rows.none()
        page = Paginator(browse, 30).get_page(request.GET.get("page"))
        passages = page
    groups = OrderedDict()
    for first in passages:
        occurrences = matches.get(first.pk, [])
        last = last_passage(first, max(occurrences, key=lambda h: h.offset + h.length)) if occurrences else first
        if last is None:
            continue
        doc = first.transcript
        if doc.pk not in groups:
            drafts = []
            if can_clip(user, doc):
                for job in matching_jobs(user, doc):
                    if writable(user, doc.source, job.destination):
                        drafts.extend(
                            (
                                f"{job.uuid}/{job.revision}/{clip.number}",
                                f"{job.title} · Reel {clip.number}",
                            )
                            for clip in job.clips.all()
                        )
            groups[doc.pk] = dict(
                doc=doc,
                submission=uuid.uuid4(),
                title=doc.source.display_name if doc.source_id else doc.title,
                editable=can_clip(user, doc),
                team_source=not doc.source_id or studio_scope(doc.source.folder) == "shared",
                personal_source=not doc.source_id or doc.source.owner_id == user.pk or studio_scope(doc.source.folder) == "shared",
                drafts=drafts,
                rows=[],
            )
        text = (
            first.text
            if first.pk == last.pk
            else " ".join(
                doc.passages.filter(position__range=(first.position, last.position))
                .order_by("position")
                .values_list("text", flat=True)
            )
        )
        groups[doc.pk]["rows"].append(
            dict(
                label=clock(first.start),
                end=clock(last.end),
                time=first.start / 1000,
                text=highlighted(text, occurrences),
                kind=occurrences[0].kind if occurrences else "",
                key=signing.dumps([doc.pk, first.pk, last.pk], salt="reel-passage"),
            )
        )
    params = request.GET.copy()
    params.pop("page", None)
    counts = (
        {row["status"]: row["n"] for row in docs.order_by().values("status").annotate(n=Count("pk"))}
        if not query
        else {}
    )
    return render(
        request,
        "reels/spoken.html",
        dict(
            query=query,
            coverage=counts,
            groups=groups.values(),
            page=page,
            params=params.urlencode(),
            file=file,
            recording=selected,
            docs=docs[:50] if not query else [],
            too_long=len(tokens) > MAX_WORDS,
            exact=exact,
            match_count=sum(map(len, matches.values())),
        ),
    )


@login_required
@never_cache
@require_safe
def playback(request, doc_id):
    doc = get_object_or_404(visible(request.user), pk=doc_id, status="ready")
    if doc.source_id:
        if not can_preview(request.user, doc.source):
            raise Http404
        response = stream_video(request, open_file(doc.source))
        if doc.source.mime_type.startswith("video/"):
            response["Content-Type"] = doc.source.mime_type
        response["Content-Security-Policy"] = "sandbox"
        return response
    try:
        return stream_video(request, private_media(doc).open("rb"))
    except FileNotFoundError:
        raise Http404


def merge(ranges):
    merged = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


@login_required
@require_POST
def create_clip(request, doc_id):
    back = reverse("reels:spoken") + f"?recording={doc_id}"
    try:
        with transaction.atomic():
            if not visible(request.user).filter(pk=doc_id, status="ready").update(status=F("status")):
                raise Http404
            doc = get_object_or_404(visible(request.user), pk=doc_id, status="ready")
            if not can_clip(request.user, doc):
                raise PermissionDenied
            keys = request.POST.getlist("passage")
            if not 1 <= len(keys) <= 64:
                raise ValueError("Select 1–64 passages from this recording.")
            selected = []
            for key in keys:
                who, a, b = signing.loads(key, salt="reel-passage")
                if who != doc.pk:
                    raise ValueError("Choose passages from the same recording.")
                first = get_object_or_404(doc.passages, pk=a)
                last = get_object_or_404(doc.passages, pk=b, position__gte=first.position)
                selected.append([first.start, last.end])
            recording_title = Path(doc.source.display_name).stem if doc.source_id else doc.title
            title = (request.POST.get("title") or recording_title)[:100]
            chosen = request.POST.get("draft")
            if chosen:
                value, revision, number = chosen.split("/")
                jobs = matching_jobs(request.user, doc).filter(uuid=value, revision=int(revision))
                if not jobs.update(
                    revision=F("revision") + 1, draft_at=timezone.now(), updated=timezone.now(), last_editor=request.user
                ):
                    raise ValueError("This draft changed. Reload the search and choose the current draft.")
                job = ReelJob.objects.get(uuid=value)
                require_access(job, actor=request.user)
                clip = get_object_or_404(job.clips, number=int(number))
                selected.extend(clip.kept)
            else:
                submission = (
                    uuid.UUID(request.POST["submission"]) if "submission" in request.POST else uuid.uuid4()
                )
                if submission.version != 4:
                    raise ValueError("Reload the search form.")
                previous = ReelJob.objects.filter(uuid=submission, creator=request.user).first()
                if previous:
                    require_access(previous)
                    return redirect("reels:detail", previous.uuid)
                choice = request.POST.get("workspace")
                if not choice and doc.source_id and studio_scope(doc.source.folder) != "shared":
                    choice = "personal" if doc.source.owner_id == request.user.pk else "source"
                if choice == "source" and doc.source_id and doc.source.owner_id != request.user.pk:
                    scope = ""
                else:
                    scope = destination_scope(choice, request.user, doc.source)
                job = ReelJob.objects.create(
                    uuid=submission,
                    source=doc.source,
                    source_checksum=doc.digest if doc.source_id else "",
                    youtube_id=doc.youtube_id,
                    media_digest=doc.digest if doc.youtube_id else "",
                    creator=request.user,
                    title=recording_title,
                    language=doc.language,
                    duration=doc.duration,
                    requested=1,
                    draft_at=timezone.now(),
                    destination=default_destination(request.user, doc.source, recording_title, doc.youtube_id, workspace=scope),
                    workspace=scope,
                    template_snapshot=builtin_entry("plain"),
                )
                clip = ReelClip(job=job, number=1, title=title)
            ranges = intervals(merge(selected), round(doc.duration * 1000))
            if chosen:
                if not clip.effects.get("autoCover"):
                    clip.cover = move_cover(clip.kept, ranges, clip.effects, clip.cover)
            else:
                clip.start, clip.end = ranges[0][0] / 1000, ranges[-1][1] / 1000
            clip.ranges = ranges
            clip.save()
            reel_event(job, "REEL_DRAFT_SAVED", request.user)
        return redirect("reels:detail", job.uuid)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect(back)
    except (ValueError, signing.BadSignature):
        messages.error(
            request,
            "Could not add these passages. Check the draft revision, destination and selection, then try again.",
        )
        return redirect(back)


@login_required
@require_safe
def for_batch(request, value):
    job = get_object_or_404(visible_jobs(request.user), uuid=value)
    require_access(job, destination=False, actor=request.user)
    url = reverse("reels:spoken")
    if job.source_id:
        return redirect(url + f"?source={job.source.uuid}")
    doc = (
        visible(request.user)
        .filter(
            youtube_id=job.youtube_id,
            digest=job.media_digest or job.indexed_youtube_digest,
            language=job.language,
        )
        .first()
    )
    if doc:
        return redirect(url + f"?recording={doc.pk}")
    messages.info(request, "The transcript will appear once this recording is indexed.")
    return redirect(url)
