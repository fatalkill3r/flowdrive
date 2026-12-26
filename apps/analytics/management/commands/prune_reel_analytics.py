from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.analytics.models import AudienceDay, AudienceVisit, NetworkSample


class Command(BaseCommand):
    help = "Expire browser-level data after 90 days and reel summaries after 13 calendar months."

    def handle(self, **options):
        today = timezone.localdate()
        month = today.year * 12 + today.month - 1 - 12
        start = today.replace(year=month // 12, month=month % 12 + 1, day=1)
        NetworkSample.objects.filter(at__lt=timezone.now() - timedelta(days=7)).delete()
        AudienceVisit.objects.filter(day__lt=today - timedelta(days=89)).delete()
        AudienceDay.objects.filter(day__lt=start).delete()
