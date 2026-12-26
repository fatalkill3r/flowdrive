"""Reclassify photos in one completed scan, preserving edits and approvals."""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.granth import grouping, recognition
from apps.granth.assets import path_for
from apps.granth.models import Batch


class Command(BaseCommand):
    help = (
        "Refresh page types for editable catalogue photos in one bulk scan. Never combines entries."
    )

    def add_arguments(self, parser):
        parser.add_argument("batch", type=int)
        parser.add_argument(
            "--refresh",
            action="store_true",
            help="Also refresh previously classified photos.",
        )

    def handle(self, *args, **opts):
        job = Batch.objects.filter(
            pk=opts["batch"], kind="scan", state__in=grouping.CLOSED_BATCH
        ).first()
        if not job:
            raise CommandError("Choose a completed scan.")
        updated = 0
        for e in grouping.available(job):
            previous = e.ocr.get("page", {})
            if previous and not opts["refresh"]:
                continue
            frame = recognition.image_of(path_for(e.photo, e.owner))
            if "Rotated" in e.photo.method:
                frame = frame.rotate(int(e.photo.method.split()[-1][:-1]), expand=True)
            page = recognition.page_info(e.photo, recognition.jpeg(frame, 1480))
            if previous.get("reviewed"):
                page["reviewed"] = previous["reviewed"]
            try:
                updated += grouping.apply_page(job, e.choice, e.photo.checksum, page)
            except ValidationError:
                self.stderr.write(f"Draft {e.pk} changed. Skipped.")
        job.refresh_from_db()
        photos = grouping.available(job)
        self.stdout.write(
            f"{updated} updated, {len(photos)} eligible, {len(grouping.suggestions(job, photos))} suggestions"
        )
