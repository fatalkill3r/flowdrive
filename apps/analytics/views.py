import csv
import json
from collections import defaultdict
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Avg, Count, FloatField, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from apps.activity.models import Activity
from apps.audit.models import AuditEvent
from apps.reels.models import ReelClip, ReelJob, YouTubeRecording
from apps.reels.workspaces import visible_jobs
from apps.sharing.models import ShareLink
from apps.sharing.public_views import _file_for_link, _unlocked
from apps.sharing.selectors.shared_items import accessible_ids
from apps.sharing.services.permissions import can_preview

from .models import AudienceDay, AudienceVisit, NetworkPolicy, NetworkSample
from .tracking import eligible_request, progress, scope, visitor_key

PERMISSION = "analytics.view_platform_analytics"
SOURCES = {
    "email": "Automation email",
    "public": "Public reel link",
    "folder": "Public folder",
    "drive": "Signed-in Drive",
}
TOTALS = (
    "opens",
    "views",
    "downloads",
    "zip_downloads",
    "viewers",
    "completed",
    "watched_ms",
)


@require_POST
@never_cache
def playback(request):
    if not eligible_request(request):
        return HttpResponse(status=204)
    if len(request.body) > 24000:
        return HttpResponseBadRequest()
    try:
        payload = json.loads(request.body)
        visit_id, share, actor = signing.loads(
            payload["ticket"], salt="reel-playback", max_age=86400
        )
        rows = payload["ranges"]
    except (ValueError, TypeError, KeyError, signing.BadSignature):
        return HttpResponseBadRequest()
    visit = get_object_or_404(
        AudienceVisit.objects.select_related("clip__output"), pk=visit_id
    )
    clip, item = visit.clip, visit.clip.output
    if (
        not item
        or item.is_deleted
        or not item.has_reel_cover
        or not constant_time_compare(
            visitor_key(request, visit.day, clip.pk), visit.visitor
        )
    ):
        raise Http404
    if share:
        link = get_object_or_404(ShareLink, pk=share[0])
        if not link.available or scope(link) != share or not _unlocked(request, link):
            raise Http404
        _file_for_link(link, item.uuid)
    elif (
        not request.user.is_authenticated
        or actor != request.user.pk
        or not can_preview(request.user, item)
    ):
        raise Http404
    length = max(1, round(clip.finished_runtime * 1000))
    if not isinstance(rows, list) or len(rows) > 256:
        return HttpResponseBadRequest()
    valid = []
    for row in rows:
        if (
            not isinstance(row, list)
            or len(row) != 2
            or any(type(n) is not int for n in row)
            or not 0 <= row[0] <= row[1] <= length + 500
        ):
            return HttpResponseBadRequest()
        if row[0] < min(row[1], length):
            valid.append([row[0], min(row[1], length)])
    return HttpResponse(status=204 if progress(visit, valid, length) else 410)


def period(request):
    today = timezone.localdate()
    try:
        count = int(request.GET.get("days", 30))
    except ValueError:
        count = 30
    if count not in (1, 7, 30, 90, 365):
        count = 30
    day = today - timedelta(days=count - 1)
    since = timezone.make_aware(datetime.combine(day, time.min))
    rollout = (
        MigrationRecorder.Migration.objects.filter(app="analytics", name="0001_initial")
        .values_list("applied", flat=True)
        .first()
    )
    return {
        "days": count,
        "since": since,
        "day": day,
        "last": today,
        "periods": [1, 7, 30, 90, 365],
        "rollout": rollout,
        "platform": request.user.has_perm(PERMISSION),
    }


def scoped_jobs(user):
    if user.has_perm(PERMISSION):
        return ReelJob.objects.all()
    if not user.has_perm("reels.use_reel_studio"):
        raise PermissionDenied
    return visible_jobs(user)


def scoped_clips(user, jobs):
    clips = ReelClip.objects.filter(job__in=jobs, saved_at__isnull=False)
    if not user.has_perm(PERMISSION):
        shared, _ = accessible_ids(user)
        clips = clips.filter(
            Q(output__owner=user) | Q(output_id__in=shared),
            output__is_deleted=False,
            output__owner__is_active=True,
        )
    return clips


def sums(rows):
    return rows.aggregate(**{k: Coalesce(Sum(k), 0) for k in TOTALS})


def human_counts(s):
    views = s["views"]
    s["avg_seconds"] = round(s["watched_ms"] / 1000 / views, 1) if views else 0
    s["completion_rate"] = round(100 * s["completed"] / views) if views else 0
    return s


def trend(context, series):
    """Show a bounded number of date buckets even for a full year."""
    step = {1: 1, 7: 1, 30: 3, 90: 7, 365: 30}[context["days"]]
    first, last = context["day"], context["last"]
    buckets = []
    counts = dict(series)
    while first <= last:
        stop = min(first + timedelta(days=step - 1), last)
        n = sum(
            counts.get(first + timedelta(days=i), 0)
            for i in range((stop - first).days + 1)
        )
        buckets.append({"from": first, "to": stop, "count": n})
        first = stop + timedelta(days=1)
    peak = max([1] + [row["count"] for row in buckets])
    for row in buckets:
        row["height"] = round(100 * row["count"] / peak)
    return buckets


def csv_report(name, headers, rows):
    response = HttpResponse(
        content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
    )
    response.write("\ufeff")
    w = csv.writer(response)
    w.writerow(headers)
    for row in rows:
        w.writerow(
            [
                "'" + v
                if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                else v
                for v in row
            ]
        )
    return response


@login_required
@never_cache
def reels(request):
    ctx = period(request)
    jobs = scoped_jobs(request.user).exclude(workflow="topic_scan")
    available = YouTubeRecording.objects.filter(video_id__in=jobs.values("youtube_id"))
    ctx["channels"] = (
        available.order_by("channel_name")
        .values_list("channel_id", "channel_name")
        .distinct()
    )
    channel = request.GET.get("channel", "")
    if channel:
        jobs = jobs.filter(
            youtube_id__in=available.filter(channel_id=channel).values("video_id")
        )
    origin = request.GET.get("origin", "")
    if origin in ("automation", "manual"):
        jobs = jobs.filter(channel_upload__isnull=origin == "manual")
    workspace = request.GET.get("workspace", "")
    if workspace in ("personal", "shared"):
        jobs = jobs.filter(workspace=workspace)
    query = request.GET.get("q", "").strip()[:120]
    if query:
        jobs = jobs.filter(
            Q(title__icontains=query) | Q(clips__title__icontains=query)
        ).distinct()
    clips = scoped_clips(request.user, jobs)
    if query:
        clips = clips.filter(Q(title__icontains=query) | Q(job__title__icontains=query))
    since = ctx["since"]
    rows = AudienceDay.objects.filter(clip__in=clips, day__gte=ctx["day"])

    def creation_count(automated):
        return clips.filter(
            saved_at__gte=since, job__channel_upload__isnull=not automated
        ).count()

    cutoff = Q(audience_days__day__gte=ctx["day"])
    listing = clips.select_related("job", "output", "job__creator").annotate(
        **{
            k: Coalesce(Sum("audience_days__" + k, filter=cutoff), 0)
            for k in ("views", "opens", "downloads")
        }
    )
    sort = request.GET.get("sort", "views")
    ordering = {
        "views": "-views",
        "downloads": "-downloads",
        "recent": "-saved_at",
    }.get(sort, "-views")
    listing = listing.order_by(ordering, "-saved_at", "pk")
    if request.GET.get("format") == "csv":
        return csv_report(
            "reel-analytics",
            [
                "Reel",
                "Recording",
                "Creator",
                "Saved (IST)",
                "Opens",
                "Views",
                "Downloads started",
            ],
            (
                (
                    c.title,
                    c.job.title,
                    c.job.creator.username,
                    timezone.localtime(c.saved_at).isoformat(),
                    c.opens,
                    c.views,
                    c.downloads,
                )
                for c in listing.iterator()
            ),
        )
    events = AuditEvent.objects.filter(
        object_type="reeljob",
        created_at__gte=since,
        object_uuid__in=jobs.values("uuid"),
    )
    times = events.filter(event_type="REEL_RENDER_FINISHED").aggregate(
        render=Avg("metadata__seconds", output_field=FloatField()),
        total=Avg("metadata__request_seconds", output_field=FloatField()),
    )
    ctx["trend"] = trend(
        ctx, rows.values("day").annotate(n=Sum("views")).values_list("day", "n")
    )
    ctx.update(
        section="reels",
        totals=human_counts(sums(rows)),
        manual=creation_count(False),
        automated=creation_count(True),
        created=clips.filter(saved_at__gte=since).count(),
        projects=jobs.filter(created__gte=since).count(),
        drafts=events.filter(event_type="REEL_DRAFT_SAVED").count(),
        requested=events.filter(event_type="REEL_RENDER_REQUESTED").count(),
        attempts=events.filter(event_type="REEL_RENDER_STARTED").count(),
        failures=events.filter(event_type="REEL_RENDER_FAILED").count(),
        average_render=round(times["render"]) if times["render"] is not None else None,
        request_time=round(times["total"]) if times["total"] is not None else None,
        page=Paginator(listing, 30).get_page(request.GET.get("page")),
        query=query,
        origin=origin,
        channel=channel,
        workspace=workspace,
        sort=sort,
    )
    return render(request, "analytics/reels.html", ctx)


@login_required
@never_cache
def reel(request, key):
    ctx = period(request)
    clip = get_object_or_404(
        scoped_clips(request.user, scoped_jobs(request.user)).select_related(
            "job", "output"
        ),
        output_key=key,
    )
    rows = AudienceDay.objects.filter(clip=clip, day__gte=ctx["day"])
    totals = human_counts(sums(rows))
    daily = (
        rows.values("day")
        .annotate(
            plays=Sum("views"),
            people=Sum("viewers"),
            files=Sum("downloads"),
            opens_count=Sum("opens"),
        )
        .order_by("-day")
    )
    if request.GET.get("format") == "csv":
        return csv_report(
            "reel-daily",
            ["Date (IST)", "Opens", "Views", "Daily viewers", "Downloads started"],
            (
                (d["day"], d["opens_count"], d["plays"], d["people"], d["files"])
                for d in daily
            ),
        )
    coverage = [0] * 10
    for bins in rows.values_list("retention", flat=True):
        for i, x in enumerate(bins):
            coverage[i] += x
    legacy = (
        Activity.objects.filter(
            object_uuid=clip.output.uuid,
            created_at__gte=ctx["since"],
            created_at__lt=ctx["rollout"],
        )
        if clip.output and ctx["rollout"]
        else Activity.objects.none()
    )
    ctx.update(
        legacy_opens=legacy.filter(action__in=["view", "public_access"]).count(),
        legacy_downloads=legacy.filter(
            action__in=["download", "public_download"]
        ).count(),
        countries=rows.values("country").annotate(n=Sum("views")).order_by("-n"),
        section="reels",
        clip=clip,
        totals=totals,
        daily=daily,
        retention=[
            (
                i * 10,
                (i + 1) * 10,
                round(100 * n / totals["views"]) if totals["views"] else 0,
                round(clip.finished_runtime * i / 10, 2),
            )
            for i, n in enumerate(coverage)
        ],
        sources=[
            (SOURCES.get(x["source"], x["source"]), x["n"])
            for x in rows.values("source").annotate(n=Sum("views")).order_by("-n")
        ],
        devices=rows.values("device").annotate(n=Sum("views")).order_by("-n"),
        playable=bool(clip.output and can_preview(request.user, clip.output)),
    )
    return render(request, "analytics/reel.html", ctx)


def human_actions():
    return Activity.objects.exclude(
        action__in=["public_access", "public_download", "request_upload"]
    ).exclude(metadata__has_key="reel_job")


def people_data(since):
    actions = human_actions().filter(created_at__gte=since)
    # Worker exports are recorded as file uploads on behalf of a creator. Only human actions count here.
    edits = AuditEvent.objects.filter(
        created_at__gte=since,
        event_type__in=["REEL_DRAFT_SAVED", "REEL_RENDER_REQUESTED"],
        actor__isnull=False,
    )
    jobs = ReelJob.objects.filter(
        created__gte=since, channel_upload__isnull=True
    ).exclude(workflow="topic_scan")
    stats = defaultdict(lambda: {"actions": 0, "last_action": None, "logins": 0})
    for qs, who, when in (
        (actions, "user_id", "created_at"),
        (edits, "actor_id", "created_at"),
        (jobs, "creator_id", "created"),
    ):
        for row in qs.order_by().values(who).annotate(n=Count("pk"), last=Max(when)):
            s = stats[row[who]]
            s["actions"] += row["n"]
            if not s["last_action"] or row["last"] > s["last_action"]:
                s["last_action"] = row["last"]
    logins = AuditEvent.objects.filter(created_at__gte=since, event_type="LOGIN")
    for row in logins.exclude(actor=None).values("actor_id").annotate(n=Count("pk")):
        stats[row["actor_id"]]["logins"] = row["n"]
    return stats, logins


@login_required
@permission_required(PERMISSION, raise_exception=True)
@never_cache
def users(request, user_id=None):
    ctx = period(request)
    since = ctx["since"]
    stats, logins = people_data(since)
    User = get_user_model()
    recent = human_actions().filter(created_at__gte=since)
    if user_id is not None:
        subject = get_object_or_404(User, pk=user_id)
        entries = []
        for stamp, kind, obj in recent.filter(user=subject).values_list(
            "created_at", "action", "object_name"
        )[:100]:
            entries.append((stamp, kind.replace("_", " ").capitalize(), obj))
        history = AuditEvent.objects.filter(
            actor=subject,
            created_at__gte=since,
            event_type__in=[
                "LOGIN",
                "LOGOUT",
                "REEL_DRAFT_SAVED",
                "REEL_RENDER_REQUESTED",
            ],
        )
        for stamp, kind, obj in history.values_list(
            "created_at", "event_type", "object_name"
        )[:100]:
            entries.append((stamp, kind.replace("_", " ").capitalize(), obj))
        manual = ReelJob.objects.filter(
            creator=subject, channel_upload__isnull=True, created__gte=since
        ).exclude(workflow="topic_scan")
        for stamp, title in manual.order_by("-created").values_list("created", "title")[
            :100
        ]:
            entries.append((stamp, "Started project", title))
        entries.sort(reverse=True)
        ctx.update(
            subject=subject,
            history=entries[:100],
            counts=stats[subject.pk],
            section="users",
        )
        return render(request, "analytics/user.html", ctx)
    accounts = list(User.objects.order_by("username"))
    creations = dict(
        ReelClip.objects.filter(saved_at__gte=since, job__channel_upload__isnull=True)
        .order_by()
        .values("job__creator_id")
        .annotate(n=Count("pk"))
        .values_list("job__creator_id", "n")
    )
    for u in accounts:
        u.metrics = stats[u.pk]
        u.created_reels = creations.get(u.pk, 0)
    if request.GET.get("format") == "csv":
        return csv_report(
            "user-analytics",
            [
                "Username",
                "Logins",
                "Actions",
                "Reels created",
                "Last action in period (IST)",
            ],
            (
                (
                    u.username,
                    u.metrics["logins"],
                    u.metrics["actions"],
                    u.created_reels,
                    timezone.localtime(u.metrics["last_action"]).isoformat()
                    if u.metrics["last_action"]
                    else "",
                )
                for u in accounts
            ),
        )

    def active_days(days):
        cutoff = timezone.make_aware(
            datetime.combine(timezone.localdate() - timedelta(days=days - 1), time.min)
        )
        metrics, _ = people_data(cutoff)
        return sum(bool(s["actions"] or s["logins"]) for s in metrics.values())

    ctx["trend"] = trend(
        ctx,
        logins.order_by()
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(n=Count("pk"))
        .values_list("day", "n"),
    )
    ctx.update(
        section="users",
        logins=logins.count(),
        signed_in=logins.exclude(actor=None).values("actor").distinct().count(),
        active=sum(bool(s["actions"] or s["logins"]) for s in stats.values()),
        today_active=active_days(1),
        week_active=active_days(7),
        failed=AuditEvent.objects.filter(
            event_type="LOGIN_FAILED", created_at__gte=since
        ).count(),
        page=Paginator(accounts, 40).get_page(request.GET.get("page")),
    )
    return render(request, "analytics/users.html", ctx)


@login_required
@permission_required("adminpanel.view_audit_log", raise_exception=True)
@never_cache
def network(request):
    from django.shortcuts import redirect

    from apps.audit.services.audit import record

    if request.method == "POST":
        if not request.user.has_perm("adminpanel.manage_system_settings"):
            raise PermissionDenied
        enabled = request.POST.get("enabled") == "on"
        with transaction.atomic():
            NetworkPolicy.objects.update_or_create(pk=1, defaults={"enabled": enabled})
            record(
                "ANALYTICS_NETWORK_SETTING", request.user, metadata={"enabled": enabled}
            )
        return redirect("analytics:network")
    samples = NetworkSample.objects.filter(
        at__gte=timezone.now() - timedelta(days=7)
    ).order_by("-at")
    record("ANALYTICS_NETWORK_VIEWED", request.user)
    return render(
        request,
        "analytics/network.html",
        {
            "enabled": NetworkPolicy.objects.filter(pk=1, enabled=True).exists(),
            "page": Paginator(samples.select_related("clip", "actor"), 50).get_page(
                request.GET.get("page")
            ),
        },
    )
