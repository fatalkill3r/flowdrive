from django.core.management.base import BaseCommand
from django.db import transaction

from apps.reels.models import Transcript, TranscriptPassage
from apps.reels.speech_search import index_sounds


class Command(BaseCommand):
    help = "Rebuild the Hinglish index from stored passages, one recording per transaction."

    def handle(self, **options):
        ids = list(Transcript.objects.filter(status="ready").values_list("pk", flat=True))
        total = 0
        for pk in ids:
            with transaction.atomic():
                rows = TranscriptPassage.objects.filter(transcript_id=pk).only("pk", "searchable", "prefix_length")
                total += index_sounds(rows)
        self.stdout.write(f"Indexed {total} passages across {len(ids)} recordings.")
