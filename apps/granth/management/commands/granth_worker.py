"""Single consumer. A restart can repeat recognition, never an inventory posting."""

import fcntl
import logging
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from apps.granth.assets import path_for
from apps.granth.models import Batch, Entry
from apps.granth.recognition import suggest
from apps.notifications.services.notifications import notify_user

log = logging.getLogger("filebox")


def finish(batch):
    if batch.entries.filter(state__in=["queued", "scanning"]).exists():
        return
    if Batch.objects.filter(pk=batch.pk, state__in=["running", "paused"]).update(
        state="done", updated=timezone.now()
    ):
        notify_user(
            batch.owner,
            "inventory",
            "Granth scans finished",
            batch.name + " · Review suggestions and check any failed scans.",
            reverse("granth:batch", args=[batch.uuid]),
        )


def scan():
    entry = (
        Entry.objects.filter(state="queued")
        .exclude(batch__state__in=["paused", "cancelled"])
        .order_by(F("batch_id").asc(nulls_first=True), "pk")
        .first()
    )
    if not entry:
        return False
    if not Entry.objects.filter(pk=entry.pk, state="queued").update(
        state="scanning", updated=timezone.now()
    ):
        return True
    try:
        if not entry.owner.has_perm("granth.record_granth"):
            raise PermissionError
        files = [(a, path_for(a, entry.owner)) for a in entry.assets.all()]
        entry.ocr = suggest(files, entry.language, bulk=bool(entry.batch_id))
        if "page" in entry.ocr:
            photo = files[0][0]
            photo.kind = entry.ocr["page"]["kind"]
            photo.save(update_fields=["kind"])
        entry.data = {**entry.data, **entry.ocr["fields"]}
        entry.state = "ready"
        entry.message = (
            ""
            if entry.ocr["fields"].get("title")
            else "Title unclear. Enter the printed title below."
        )
    except Exception:
        log.exception("Could not scan granth entry %s", entry.pk)
        entry.state = "failed"
        entry.message = "Could not read the source. Check access, file integrity or PDF password. Retry or enter the details by hand."
    entry.revision += 1
    entry.save()
    if entry.batch_id:
        finish(entry.batch)
    return True


def export():
    from apps.granth.sheets import generate, report_file

    job = Batch.objects.filter(kind="export", state="queued").order_by("pk").first()
    if not job:
        return False
    job.state = "running"
    job.save()
    try:
        path = report_file(job)
        generate(job, path)
        job.state = "done"
        job.message = "Report ready for download for 24 hours."
    except Exception:
        log.exception("Granth export failed %s", job.pk)
        job.state = "failed"
        job.message = "Report unavailable. Check your permissions and try again."
    job.save()
    notify_user(
        job.owner,
        "inventory",
        "Granth export " + job.state,
        job.name,
        reverse("granth:batch", args=[job.uuid]),
    )
    return True


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **opts):
        root = settings.GRANTH_WORK_ROOT
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (root / "worker.lock").open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            Entry.objects.filter(state="scanning").update(state="queued")
            Batch.objects.filter(kind="export", state="running").update(state="queued")
            for batch in Batch.objects.filter(kind="scan", state="running"):
                finish(batch)
            expiry = 0
            while True:
                close_old_connections()
                if time.monotonic() >= expiry:
                    for job in Batch.objects.filter(
                        kind="export",
                        state__in=["done", "failed"],
                        updated__lt=timezone.now() - timedelta(days=1),
                    ):
                        for ext in ("csv", "xlsx"):
                            (root / f"{job.uuid}.{ext}").unlink(missing_ok=True)
                        job.state = "expired"
                        job.message = "Report expired. Create a new export."
                        job.save()
                    expiry = time.monotonic() + 600
                wrote = export()
                read = scan()
                if not (wrote or read):
                    if opts["once"]:
                        return
                    time.sleep(2)
