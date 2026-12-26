"""First-party engagement for rendered reel files. All times in the player protocol are milliseconds."""

import logging
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.db import DatabaseError, transaction
from django.db.models import F
from django.shortcuts import render
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .models import AudienceDay, AudienceVisit
from .network import network_info, sample

COOKIE = "dd_reel_browser"
IDLE = timedelta(minutes=30)
BOT = re.compile(
    r"bot\b|crawler|spider|facebookexternalhit|whatsapp|telegrambot|slack|embedly|safelinks|proofpoint|mimecast|barracuda|linkpreview",
    re.IGNORECASE,
)
log = logging.getLogger("filebox")


def eligible_request(request):
    return (
        request.method in ("GET", "POST")
        and not BOT.search(request.headers.get("User-Agent", ""))
        and "prefetch"
        not in (
            request.headers.get("Sec-Purpose", "") + request.headers.get("Purpose", "")
        ).lower()
    )


def browser(request):
    if not hasattr(request, "_reel_browser"):
        value = request.COOKIES.get(COOKIE, "")
        request._reel_browser = (
            value if re.fullmatch(r"[0-9a-f]{32}", value) else secrets.token_hex(16)
        )
    return request._reel_browser


def set_cookie(request, response):
    if (
        getattr(request, "_reel_browser", None)
        and request.COOKIES.get(COOKIE) != request._reel_browser
    ):
        response.set_cookie(
            COOKIE,
            request._reel_browser,
            max_age=86400,
            httponly=True,
            secure=request.is_secure(),
            samesite="Lax",
            path=settings.FORCE_SCRIPT_NAME or "/",
        )
    return response


def visitor_key(request, day, clip_id):
    return salted_hmac(
        "reel-daily-browser", f"{day}/{clip_id}/{browser(request)}", algorithm="sha256"
    ).hexdigest()


def record(request, clip, action, link=None):
    now = timezone.now()
    day = timezone.localdate(now)
    visitor = visitor_key(request, day, clip.pk)
    source = "drive"
    if link:
        source = "folder" if link.folder_id else "public"
        if request.GET.get("src") == "channel-email":
            source = "email"
    device = (
        "mobile"
        if re.search(
            r"mobile|android|iphone|ipad|tablet",
            request.headers.get("User-Agent", ""),
            re.IGNORECASE,
        )
        else "desktop"
    )
    address, country = network_info(request)
    with transaction.atomic():
        # Acquire the SQLite write lock before looking up a visit or validating a retry.
        visits = AudienceVisit.objects.filter(
            clip=clip,
            day=day,
            visitor=visitor,
            source=source,
            last_seen__gte=now - IDLE,
        )
        visits.update(last_seen=now)
        visit = visits.order_by("-last_seen").first()
        if not visit:
            visit = AudienceVisit.objects.create(
                clip=clip,
                day=day,
                visitor=visitor,
                source=source,
                device=device,
                country=country,
                last_seen=now,
            )
        bucket, _ = AudienceDay.objects.get_or_create(
            clip=clip,
            day=day,
            source=visit.source,
            device=visit.device,
            country=visit.country,
        )
        if action != "opens":
            stamp = "last_zip" if action == "zip_downloads" else "last_download"
            if getattr(visit, stamp) and getattr(visit, stamp) > now - timedelta(
                minutes=1
            ):
                return visit
            setattr(visit, stamp, now)
            visit.save(update_fields=[stamp])
        AudienceDay.objects.filter(pk=bucket.pk).update(**{action: F(action) + 1})
        sample(address, action, clip, None if link else request.user)
        return visit


def scope(link):
    return (
        [link.pk, salted_hmac("reel-link-version", link.token).hexdigest()]
        if link
        else None
    )


def preview_page(request, template, context):
    item = context["item"]
    if not item.is_deleted and item.has_reel_cover and eligible_request(request):
        link = context.get("link")
        try:
            visit = record(request, item.reel_clip, "opens", link)
            context["reel_visit"] = signing.dumps(
                [str(visit.pk), scope(link), None if link else request.user.pk],
                salt="reel-playback",
            )
        except DatabaseError:
            log.exception("Reel analytics could not record an open")
    response = render(request, template, context)
    if context.get("reel_visit"):
        response["Cache-Control"] = "private, no-store"
    return set_cookie(request, response)


def downloaded(request, response, items, link=None, *, archive=False):
    if eligible_request(request):
        try:
            for item in items:
                if item.has_reel_cover:
                    record(
                        request,
                        item.reel_clip,
                        "zip_downloads" if archive else "downloads",
                        link,
                    )
        except DatabaseError:
            log.exception("Reel analytics could not record a download")
    return set_cookie(request, response)


def merge_ranges(rows):
    merged = []
    for a, b in sorted(rows):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])
    return merged


def metrics(ranges, length):
    watched = sum(b - a for a, b in ranges)
    qualified = watched >= (3000 if length >= 3000 else max(1, length - 80))
    # A retention bin counts a session that watched at least half of that tenth.
    bins = []
    for i in range(10):
        lo, hi = i * length / 10, (i + 1) * length / 10
        coverage = sum(max(0, min(b, hi) - max(a, lo)) for a, b in ranges)
        bins.append(int(qualified and coverage >= (hi - lo) / 2))
    return watched, qualified, qualified and watched >= length * 0.9, bins


@transaction.atomic
def progress(visit, rows, length):
    now = timezone.now()
    # An already-open player can start later. The signed page ticket bounds its lifetime.
    if not AudienceVisit.objects.filter(pk=visit.pk).update(last_seen=now):
        return False
    visit.refresh_from_db()
    merged = merge_ranges(visit.ranges + rows)
    if merged == visit.ranges:
        return True
    old_ms, old_view, old_end, old_bins = metrics(visit.ranges, length)
    ms, view, end, bins = metrics(merged, length)
    first_today = (
        view
        and not old_view
        and not AudienceVisit.objects.filter(
            clip_id=visit.clip_id, day=visit.day, visitor=visit.visitor, qualified=True
        ).exists()
    )
    bucket = AudienceDay.objects.get(
        clip_id=visit.clip_id,
        day=visit.day,
        source=visit.source,
        device=visit.device,
        country=visit.country,
    )
    bucket.views += int(view) - int(old_view)
    bucket.completed += int(end) - int(old_end)
    bucket.viewers += int(first_today)
    bucket.watched_ms += (ms if view else 0) - (old_ms if old_view else 0)
    bucket.retention = [
        value + new - old
        for value, new, old in zip(bucket.retention or [0] * 10, bins, old_bins)
    ]
    bucket.save(
        update_fields=["views", "completed", "viewers", "watched_ms", "retention"]
    )
    visit.ranges, visit.qualified = merged, view
    visit.save(update_fields=["ranges", "qualified"])
    return True
