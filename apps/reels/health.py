"""Independent health checks for channel monitoring, processing and delivery."""

import fcntl
import json
import logging
import shutil
import subprocess
import uuid
from datetime import timedelta
from urllib.parse import urlsplit
from urllib.request import urlopen

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.validators import validate_email
from django.db.models import Q
from django.utils import timezone

from .models import ChannelAutomation, ChannelUpload, ReelJob
from .pipeline import SPEECH_PENDING, llm_endpoint, save

log = logging.getLogger("filebox")
SERVICES = ("flowdrive", "flowdrive-channels", "flowdrive-reels", "flowdrive-transcripts", "flowdrive-granth")


def infrastructure():
    issues = {}
    result = subprocess.run(
        ["systemctl", "is-active", *SERVICES], capture_output=True, text=True, timeout=10,
    )
    statuses = result.stdout.splitlines()
    if len(statuses) != len(SERVICES):
        issues["systemd"] = "Could not check DhruvDrive services on the server."
    else:
        for service, status in zip(SERVICES, statuses):
            if status != "active":
                issues[service] = f"The {service} service is {status}."
    try:
        with urlopen(llm_endpoint().split("/v1/")[0] + "/health", timeout=5) as response:
            if json.load(response).get("status") != "ok":
                raise ValueError
    except (OSError, ValueError):
        issues["model"] = "The local AI server is unavailable. Passage selection may stop."
    if shutil.disk_usage(settings.REEL_WORK_ROOT).free < 5 * 1024**3:
        issues["disk"] = "Less than 5 GB remains for processing reels."
    # Probe in a separate process so an unresponsive network mount cannot
    # indefinitely block the process responsible for sending the alert.
    try:
        subprocess.run(["test", "-w", str(settings.FILEBOX_STORAGE_ROOT)], timeout=8, check=True)
    except (subprocess.SubprocessError, OSError):
        issues["storage"] = "DhruvDrive storage is unavailable or read-only."
    return issues


def channel_issues():
    now = timezone.now()
    stale = now - timedelta(minutes=30)
    issues = {}
    for monitor in ChannelAutomation.objects.filter(enabled=True).select_related("owner"):
        if not monitor.owner.is_active or not monitor.owner.has_perm("reels.use_reel_studio"):
            issues[f"access-{monitor.pk}"] = f"{monitor.name} cannot run. Check the channel owner's Reel Studio access."
        elif (monitor.last_checked or monitor.created) < stale:
            issues[f"scan-{monitor.pk}"] = f"{monitor.name} has had no successful channel check for 30 minutes."

    uploads = ChannelUpload.objects.filter(monitor__enabled=True).filter(
        Q(state__in=["failed", "publishing", "emailing", "processing", "retrying", "detected"])
        | Q(state="skipped", job__state=ReelJob.State.EMPTY)
    ).select_related("monitor", "job")
    for upload in uploads:
        job = upload.job
        reason = ""
        if upload.state == "failed":
            reason = upload.detail or "Channel processing failed."
            if upload.download_retries:
                reason += f" Automatic download retries attempted: {upload.download_retries}."
        elif upload.state == "skipped" and not upload.options.get("topic"):
            reason = "No suitable passages were found. No reels were sent."
        elif upload.state == "processing":
            if not job:
                reason = "The reel batch is missing."
            elif job.state == ReelJob.State.REVIEW:
                reason = "Automatic rendering needs an editor to review the cuts."
            elif upload.detail == SPEECH_PENDING and upload.created < now - timedelta(minutes=90):
                reason = "No reliable speech is available for automatic cuts yet. Background retries are continuing."
            elif job.state in ("preparing", "rendering") and job.updated < now - timedelta(minutes=90):
                reason = f"Processing has stayed in the {job.state} stage for over 90 minutes."
            elif job.state in ("queued", "approved") and job.updated < stale and not ReelJob.objects.filter(
                state__in=["preparing", "rendering"]
            ).exists():
                reason = "The batch has waited over 30 minutes with no active media job."
            elif job.state in ("failed", "saved") and job.updated < stale:
                reason = "The automation has not advanced after the reel worker finished."
        elif upload.state in ("publishing", "emailing") and upload.next_attempt < stale:
            reason = "Link creation or email delivery has stalled."
        elif upload.state in ("retrying", "detected") and upload.next_attempt < stale:
            reason = "The recording check or download retry is more than 30 minutes overdue."
        elif (upload.state == "detected" and upload.created < stale and upload.detail
              and upload.detail != "Waiting for the completed recording"):
            reason = "YouTube has not supplied a usable recording status for 30 minutes."
        if reason:
            name = " ".join(f"{upload.monitor.name} · {upload.title}".split())
            url = f"{settings.FLOWDRIVE_PUBLIC_URL}/reels/channels/{upload.monitor_id}/"
            issues[f"upload-{upload.pk}-{upload.state}"] = f"{name}\n{reason}\n{url}"
    return issues


def send_report(messages):
    validate_email(settings.REEL_ALERT_EMAIL)
    domain = urlsplit(settings.FLOWDRIVE_PUBLIC_URL).hostname or "localhost"
    stamp = timezone.localtime().strftime("%d %b %Y at %H:%M %Z")
    summary = f"DhruvDrive detected a problem with Reel Studio on {stamp}."
    message = EmailMessage(
        "DhruvDrive alert · Reel Studio needs attention",
        "\n\n".join([summary, *messages, "Check the channel history before retrying an uncertain email delivery."]),
        settings.DEFAULT_FROM_EMAIL,
        [settings.REEL_ALERT_EMAIL],
        headers={"Message-ID": f"<dhruvdrive-alert-{uuid.uuid4().hex}@{domain}>"},
    )
    if message.send() != 1:
        raise OSError("The relay did not accept the Reel Studio alert.")


def check_health(*, dry_run=False):
    root = settings.REEL_WORK_ROOT
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / ".health.json"
    with (root / ".health.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = json.loads(path.read_text()) if path.exists() else {}
        issues = {}
        for key, probe in (("system", infrastructure), ("channels", channel_issues)):
            try:
                issues.update(probe())
            except Exception:
                log.exception("Reel Studio %s health check failed", key)
                issues[f"probe-{key}"] = f"The {key} health check failed. Check the server logs."
        if dry_run:
            return issues
        # Persist unsent alerts before contacting SMTP. A failed mail relay
        # must not lose an incident even if the original fault then clears.
        sent = set(previous.get("sent", [])) & issues.keys()
        pending = previous.get("pending", {})
        pending.update({k: v for k, v in issues.items() if k not in sent})
        save(path, {"sent": sorted(sent), "pending": pending})
        if pending:
            send_report([v if k in issues else f"Earlier incident, now cleared\n{v}" for k, v in pending.items()])
            save(path, {"sent": sorted(issues), "pending": {}})
        return issues
