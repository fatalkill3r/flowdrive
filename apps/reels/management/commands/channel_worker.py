import fcntl
import logging
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.reels.channel_automation import tick
from apps.reels.models import ReelDelivery


class Command(BaseCommand):
    help = "Watch YouTube channels and deliver finished DhruvDrive reels."

    def handle(self, **options):
        settings.REEL_WORK_ROOT.mkdir(parents=True, exist_ok=True)
        with (settings.REEL_WORK_ROOT / ".channel-worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ReelDelivery.objects.filter(state="sending").update(
                state="uncertain",
                detail="Worker restarted during submission. Check delivery before retrying.",
            )
            while True:
                close_old_connections()
                try:
                    tick()
                except Exception:
                    logging.getLogger("filebox").exception(
                        "Channel automation cycle interrupted"
                    )
                time.sleep(10)
