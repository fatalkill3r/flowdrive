import smtplib
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage, get_connection
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.adminpanel.models import SystemSettings
from apps.files.models import Folder
from apps.sharing.models import ShareLink
from apps.sharing.services.public_links import configure

from . import youtube_channels as youtube
from .access import PRESETS, remember_channel, require_access
from .workspaces import destination_scope
from .batches import change
from .design import layout
from .models import ChannelAutomation, ChannelUpload, ReelDelivery, ReelJob
from .pipeline import DOWNLOAD_FAILED, INCOMPLETE_RECORDING, MISSING_TRACK

INTERVAL = timedelta(minutes=10)
# A long replay can remain post-live well after the first four attempts.
RETRY_MINUTES = (15, 30, 60, 120, 360, 720)
DOWNLOAD_ERRORS = {DOWNLOAD_FAILED, INCOMPLETE_RECORDING, MISSING_TRACK}
S = ReelJob.State


def scan(monitor):
    start = timezone.now()
    name, anchors, videos = youtube.changes(monitor)
    with transaction.atomic():
        if not ChannelAutomation.objects.filter(
            pk=monitor.pk,
            enabled=True,
            owner__is_active=True,
            last_checked=monitor.last_checked,
        ).update(
            name=name[:200],
            anchors=anchors or monitor.anchors,
            last_checked=start,
            next_check=start + INTERVAL,
            error="",
        ):
            return
        monitor.refresh_from_db()
        for video, title, published in videos:
            ChannelUpload.objects.get_or_create(
                monitor=monitor,
                video_id=video,
                defaults={
                    "title": title[:255],
                    "options": {
                        **monitor.options,
                        "published": published,
                        "folder": monitor.destination_id,
                    },
                },
            )


def queue_upload(upload):
    monitor = upload.monitor
    status, published = youtube.video_status(monitor.channel_id, upload.video_id)
    if status == "waiting":
        ChannelUpload.objects.filter(pk=upload.pk, state="detected").update(
            detail="Waiting for the completed recording",
            next_attempt=timezone.now() + INTERVAL,
        )
        return
    # Flat playlist entries recovered after a long outage have no feed timestamp.
    if status == "ready" and not upload.options.get("published"):
        stamp = parse_datetime(published) if published else None
        if not stamp or timezone.is_naive(stamp):
            raise ValueError(
                "YouTube has not supplied a precise publication time for this older entry."
            )
        if stamp < monitor.created:
            status = "unavailable"
    if status in ("short", "unavailable"):
        ChannelUpload.objects.filter(pk=upload.pk, state="detected").update(
            state="skipped",
            detail=("YouTube Short excluded from channel automation." if status == "short"
                    else "Unavailable, private, or published before monitoring started."),
        )
        return
    with transaction.atomic():
        if not ChannelUpload.objects.filter(
            pk=upload.pk,
            state="detected",
            monitor__enabled=True,
            monitor__owner__is_active=True,
        ).update(state="processing", detail=""):
            return
        options = upload.options
        destination = None
        if not options["auto_folder"]:
            destination = (
                Folder.objects.active()
                .filter(pk=options["folder"], owner=monitor.owner)
                .first()
            )
            if not destination:
                raise ValueError("The selected output folder is unavailable.")
        template = options["template"]
        preset = (
            template["key"]
            if template["key"] in PRESETS
            else ("weekly" if layout(template["design"]) == "framed" else "plain")
        )
        remember_channel(upload.video_id, monitor.channel_id, monitor.name)
        job = ReelJob.objects.create(
            creator=monitor.owner,
            youtube_id=upload.video_id,
            title=upload.title,
            destination=destination,
            workspace=destination_scope(None, monitor.owner, folder=destination),
            auto_folder=destination is None,
            requested=options["count"],
            language=options["language"],
            topic=options["topic"],
            template_snapshot=template,
            preset=preset,
        )
        upload.job = job
        upload.save(update_fields=["job"])


def policy(upload):
    rules = SystemSettings.load()
    if not rules.public_sharing_enabled:
        raise ValueError("Public sharing is disabled by the administrator.")
    if int(upload.options["expiry"][:-1]) > rules.max_public_link_days:
        raise ValueError(
            "The selected link lifetime exceeds the current sharing policy."
        )
    if (
        not upload.monitor.owner.has_perm("reels.use_reel_studio")
        or not upload.job_id
        or upload.job.state != S.SAVED
    ):
        raise ValueError("The saved reel batch is unavailable.")
    require_access(upload.job)
    if (
        upload.job.creator_id != upload.monitor.owner_id
        or (upload.job.workspace != "shared" and upload.job.destination.owner_id != upload.monitor.owner_id)
    ):
        raise ValueError("Public links require an owned destination.")
    if (
        urlsplit(settings.FLOWDRIVE_PUBLIC_URL).scheme != "https"
        or not urlsplit(settings.FLOWDRIVE_PUBLIC_URL).hostname
    ):
        raise ValueError("Configure the public HTTPS DhruvDrive address before sending.")


def shared_reels(upload):
    policy(upload)
    clips = list(
        upload.job.clips.filter(included=True)
        .select_related("output")
        .order_by("number")
    )
    if not clips or any(
        not c.saved_at
        or not c.output
        or c.output.is_deleted
        or (
            c.output.owner_id != upload.monitor.owner_id and (
                upload.job.workspace != "shared"
                or c.output.folder_id != upload.job.destination_id
                or c.output.owner_id != upload.job.destination.owner_id
                or c.output.stored_name != str(c.output_key)
            )
        )
        for c in clips
    ):
        raise ValueError("A finished reel is missing or inaccessible.")
    links = []
    for clip in clips:
        link = ShareLink.objects.filter(
            file=clip.output, created_by=clip.output.owner
        ).first()
        if upload.links and (not link or link.pk not in upload.links):
            raise ValueError(
                "A public link was removed or replaced. Check the saved reels."
            )
        if not link:
            link = configure(
                clip.output.owner,
                clip.output,
                expires=upload.options["expiry"],
                allow_download=upload.options["downloads"],
            )
        if (
            not link.available
            or link.password_hash
            or link.allow_download != upload.options["downloads"]
            or not link.expires_at
            or link.expires_at
            > timezone.now() + timedelta(days=int(upload.options["expiry"][:-1]))
        ):
            raise ValueError(
                "A reel link expired, was revoked, or its sharing settings changed."
            )
        links.append((clip, link))
    return links


@transaction.atomic
def prepare_mail(upload):
    if not ChannelUpload.objects.filter(
        pk=upload.pk, state="publishing", monitor__enabled=True
    ).update(detail=""):
        return
    links = shared_reels(upload)
    upload.links = [link.pk for _, link in links]
    upload.state = "emailing"
    upload.next_attempt = timezone.now()
    upload.save(update_fields=["state", "links", "next_attempt"])
    for recipient in upload.options["recipients"]:
        ReelDelivery.objects.get_or_create(upload=upload, recipient=recipient)


def message_for(delivery, links):
    upload = delivery.upload
    base = settings.FLOWDRIVE_PUBLIC_URL.rstrip("/")
    lines = [upload.monitor.name, upload.title, ""]
    for clip, link in links:
        seconds = round(clip.finished_runtime)
        # reverse() may include FORCE_SCRIPT_NAME in a request or management command.
        path = reverse("public_sharing:item", args=[link.token])
        prefix = (settings.FORCE_SCRIPT_NAME or "").rstrip("/")
        if prefix and path.startswith(prefix + "/"):
            path = path[len(prefix) :]
        lines.extend(
            [
                f"{clip.title} ({seconds // 60}:{seconds % 60:02d})",
                base + path + "?src=channel-email",
                f"Link expires {timezone.localtime(link.expires_at):%d %b %Y %H:%M %Z}",
                "",
            ]
        )
    subject = f"{len(links)} {'reel' if len(links) == 1 else 'reels'} ready from {upload.title}"
    domain = urlsplit(base).hostname
    return EmailMessage(
        " ".join(subject.splitlines()),
        "\n".join(lines),
        settings.DEFAULT_FROM_EMAIL,
        [delivery.recipient],
        headers={"Message-ID": f"<flowdrive-reel-{upload.pk}-{delivery.pk}@{domain}>"},
    )


def send_one(delivery):
    upload = delivery.upload
    # Recheck owner access, revocation, file availability and link policy before each recipient.
    with transaction.atomic():
        if not ReelDelivery.objects.filter(
            pk=delivery.pk,
            state="pending",
            upload__state="emailing",
            upload__monitor__enabled=True,
            upload__monitor__owner__is_active=True,
        ).update(state="sending"):
            return
        message = message_for(delivery, shared_reels(upload))
    connection = get_connection()
    started = False
    try:
        connection.open()
        message.connection = connection
        started = True
        if message.send() != 1:
            raise smtplib.SMTPDataError(451, b"Not accepted")
    except (OSError, smtplib.SMTPException) as exc:
        definite = isinstance(
            exc, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused)
        )
        state = "uncertain" if started and not definite else "failed"
        ReelDelivery.objects.filter(pk=delivery.pk).update(
            state=state,
            detail=(
                "Connection interrupted after submission began. Check delivery before retrying."
                if state == "uncertain"
                else "The mail relay did not accept this delivery. Check the sender, recipient and relay."
            ),
        )
    else:
        ReelDelivery.objects.filter(pk=delivery.pk).update(
            state="sent", sent_at=timezone.now(), detail=""
        )
    finally:
        try:
            connection.close()
        except OSError:
            pass


def schedule_download_retry(upload, job):
    attempt = upload.download_retries
    if (attempt >= len(RETRY_MINUTES) or job.work_phase != "prepare" or
            job.detail not in DOWNLOAD_ERRORS or job.youtube_id != upload.video_id or
            job.archived or job.media_digest or job.clips.exists() or upload.links or upload.deliveries.exists()):
        return False
    ChannelUpload.objects.filter(
        pk=upload.pk, state="processing", job__state=S.FAILED, download_retries=attempt,
    ).update(
        state="retrying", detail=job.detail, download_retries=attempt + 1,
        next_attempt=timezone.now() + timedelta(minutes=RETRY_MINUTES[attempt]),
    )
    return True


@transaction.atomic
def retry_download(upload):
    # Claim this attempt before changing the job. A concurrent worker or manual
    # retry must never create another job, publish links or reset a delivery.
    if not ChannelUpload.objects.filter(
        pk=upload.pk, state="retrying", next_attempt__lte=timezone.now(),
        download_retries=upload.download_retries, monitor__enabled=True,
    ).update(state="processing", detail=""):
        return
    upload.refresh_from_db()
    job = upload.job
    if job and job.state == S.FAILED and job.detail in DOWNLOAD_ERRORS and job.work_phase == "prepare":
        change(upload.monitor.owner, job.uuid, "retry", S.FAILED)


def advance(upload):
    if upload.state == "detected":
        queue_upload(upload)
    elif upload.state == "retrying":
        retry_download(upload)
    elif upload.state == "processing":
        job = upload.job
        if not job:
            raise ValueError("The reel batch was deleted.")
        if job.state == S.SAVED:
            state = "review" if upload.options["review"] else "publishing"
            ChannelUpload.objects.filter(pk=upload.pk, state="processing").update(
                state=state, detail="", title=job.title, next_attempt=timezone.now()
            )
        elif job.state == S.REVIEW and job.detail.startswith("Review the ending"):
            ChannelUpload.objects.filter(pk=upload.pk, state="processing").exclude(detail=job.detail).update(detail=job.detail)
        elif job.state == S.EMPTY:
            ChannelUpload.objects.filter(pk=upload.pk).update(
                state="skipped", detail="No suitable passages were found."
            )
        elif job.state == S.FAILED and schedule_download_retry(upload, job):
            return
        elif job.state in (S.FAILED, S.CANCELLED, S.OFFLINE, S.EXPIRED):
            raise ValueError(job.detail or job.get_state_display())
    elif upload.state == "publishing":
        prepare_mail(upload)
    elif upload.state == "emailing":
        for delivery in upload.deliveries.filter(state="pending").order_by("pk"):
            send_one(delivery)
        outstanding = upload.deliveries.exclude(state="sent").first()
        if not outstanding:
            ChannelUpload.objects.filter(pk=upload.pk).update(state="sent", detail="")
        elif outstanding.state in ("failed", "uncertain"):
            raise ValueError(outstanding.detail)


def tick():
    now = timezone.now()
    for monitor in ChannelAutomation.objects.filter(
        enabled=True, owner__is_active=True, next_check__lte=now
    ):
        if not monitor.owner.has_perm("reels.use_reel_studio"):
            continue
        try:
            scan(monitor)
        except (ValueError, OSError, KeyError, IndexError, SyntaxError) as exc:
            ChannelAutomation.objects.filter(pk=monitor.pk).update(
                error=str(exc)[:350], next_check=now + INTERVAL
            )
    pending = ChannelUpload.objects.filter(
        monitor__enabled=True,
        monitor__owner__is_active=True,
        state__in=["detected", "processing", "retrying", "publishing", "emailing"],
        next_attempt__lte=now,
    )
    for upload in pending.select_related("monitor__owner", "job__destination").order_by(
        "pk"
    ):
        if not upload.monitor.owner.has_perm("reels.use_reel_studio"):
            continue
        try:
            advance(upload)
        except youtube.ChannelError as exc:
            ChannelUpload.objects.filter(pk=upload.pk, state="detected").update(
                detail=str(exc)[:350], next_attempt=timezone.now() + INTERVAL
            )
        except (ValueError, ValidationError, PermissionDenied, OSError) as exc:
            ChannelUpload.objects.filter(pk=upload.pk, state=upload.state).update(
                state="failed", detail=str(exc)[:350]
            )


@transaction.atomic
def retry_upload(upload, *, confirm=False):
    if not ChannelUpload.objects.filter(pk=upload.pk, state__in=["failed", "retrying"]).update(detail=""):
        return
    upload.refresh_from_db()
    if upload.deliveries.filter(state="uncertain").exists() and not confirm:
        raise ValueError(
            "Confirm that you checked the uncertain delivery before retrying."
        )
    if upload.links:
        upload.deliveries.filter(state__in=["failed", "uncertain"]).update(
            state="pending", detail=""
        )
        state = "emailing"
    elif upload.job_id:
        job = upload.job
        if job.state == S.FAILED:
            change(upload.monitor.owner, job.uuid, "retry", S.FAILED)
        elif job.state in (S.CANCELLED, S.EXPIRED):
            raise ValueError("This batch was cancelled or expired.")
        state = ("review" if upload.options["review"] else "publishing") if job.state == S.SAVED else "processing"
    else:
        state = "detected"
    ChannelUpload.objects.filter(pk=upload.pk).update(
        state=state, next_attempt=timezone.now(), download_retries=0
    )
