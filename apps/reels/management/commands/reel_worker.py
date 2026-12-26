import fcntl
import logging
import shutil
import threading
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections, DatabaseError

from apps.reels.jobs import expire_drafts, process_next, process_analysis
from apps.reels.models import ReelAnalysis, ReelJob


def work_topics():
    while True:
        close_old_connections()
        try:
            if process_analysis(topics_only=True):
                continue
        except DatabaseError:
            logging.getLogger("filebox").exception("Could not claim a topic request")
        time.sleep(0.35)


def work_manual():
    # Only this thread mutates a manual project's media directory.
    while True:
        close_old_connections()
        try:
            if process_next(manual_only=True):
                continue
        except Exception:
            logging.getLogger("filebox").exception("Could not process a manual video project")
        time.sleep(1)


def work_topic_scans():
    while True:
        close_old_connections()
        try:
            if process_next(scans_only=True):
                continue
        except DatabaseError:
            logging.getLogger("filebox").exception("Could not claim a topic scan")
        time.sleep(2)


class Command(BaseCommand):
    help = "Prepare and render DhruvDrive reel batches."

    def handle(self, **options):
        settings.REEL_WORK_ROOT.mkdir(parents=True, exist_ok=True)
        with (settings.REEL_WORK_ROOT / ".worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            states = ReelJob.State
            ReelJob.objects.filter(state=states.PREPARING).update(state=states.QUEUED)
            ReelJob.objects.filter(state=states.RENDERING).update(state=states.APPROVED)
            ReelAnalysis.objects.filter(status="running").update(status="queued")
            for stage in settings.REEL_WORK_ROOT.glob(".topic-task-*-*"):
                if stage.is_dir() and not stage.is_symlink():
                    shutil.rmtree(stage)
            threading.Thread(target=work_topics, name="reel-topics", daemon=True).start()
            threading.Thread(target=work_topic_scans, name="reel-topic-scans", daemon=True).start()
            threading.Thread(target=work_manual, name="manual-videos", daemon=True).start()
            cleanup_at = 0
            while True:
                close_old_connections()
                if time.monotonic() >= cleanup_at:
                    expire_drafts()
                    cleanup_at = time.monotonic() + 3600
                if not process_next(manual_only=False):
                    time.sleep(2)
