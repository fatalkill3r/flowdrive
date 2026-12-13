import fcntl
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from apps.reels.transcripts import library, discover, next_document, recover_indexes


class Command(BaseCommand):
    help = "Index existing and newly uploaded recordings for spoken-word search."

    def handle(self, **options):
        with (library() / ".worker").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            scan = 0
            while True:
                close_old_connections()
                if time.monotonic() >= scan:
                    recover_indexes()
                    discover()
                    scan = time.monotonic() + 60
                if not next_document():
                    time.sleep(3)
