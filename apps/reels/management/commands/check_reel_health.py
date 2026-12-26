from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.reels.health import check_health


class Command(BaseCommand):
    help = "Check Reel Studio services and channel delivery. Alert the configured operator once per incident."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report current issues without sending mail.")

    def handle(self, **options):
        if not options["dry_run"] and not settings.REEL_ALERT_EMAIL:
            raise CommandError("Set REEL_ALERT_EMAIL before enabling the health timer.")
        issues = check_health(dry_run=options["dry_run"])
        self.stdout.write(f"Reel Studio issues detected: {len(issues)}")
        if options["dry_run"]:
            for detail in issues.values():
                self.stdout.write(detail)
