import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from .test_support import studio_user
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.adminpanel.models import SystemSettings
from apps.files.models import Folder
from apps.sharing.models import ShareLink

from . import channel_automation as automation
from . import youtube_channels as youtube
from .design import builtin_entry
from .jobs import directory, export, prepare
from .models import ChannelAutomation

CHANNEL = "UC" + "a" * 22
OLD = "a" * 11
NEW = "b" * 11


@override_settings(
    FLOWDRIVE_PUBLIC_URL="https://simandhar.net/flowdrive",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class ChannelTests(TestCase):
    def setUp(self):
        self.user = studio_user("watcher")
        self.other = studio_user("second-owner")
        self.folder = Folder.objects.create(owner=self.user, name="My reels")
        self.client.force_login(self.user)
        self.options = {
            "template": builtin_entry("plain"),
            "count": 3,
            "topic": "",
            "language": "auto",
            "recipients": ["viewer@example.org", "second@example.org"],
            "review": False,
            "expiry": "7d",
            "downloads": False,
            "auto_folder": False,
        }
        self.monitor = ChannelAutomation.objects.create(
            owner=self.user,
            channel_id=CHANNEL,
            name="Lectures",
            anchors=[OLD],
            destination=self.folder,
            options=self.options,
        )
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            override_settings(
                REEL_WORK_ROOT=tmp / "work", FILEBOX_STORAGE_ROOT=tmp / "files"
            )
        )
        self.date = (timezone.now() + timedelta(seconds=1)).isoformat()

    def scan(self):
        rows = [(NEW, "New talk", self.date), (OLD, "Old", self.date)]
        with patch.object(youtube, "channel_head", return_value=("Lectures", rows)):
            automation.scan(self.monitor)
            self.monitor.refresh_from_db()
            automation.scan(self.monitor)
        self.assertEqual(self.monitor.uploads.count(), 1)
        return self.monitor.uploads.get()

    def queued(self):
        upload = self.scan()
        with patch.object(youtube, "video_status", return_value=("ready", self.date)):
            automation.queue_upload(upload)
        upload.refresh_from_db()
        return upload

    def test_review_can_override_individual_picture_adjustments(self):
        from .jobs import render_options

        job = self.queued().job
        job.state, job.duration = "review", 30
        job.save()
        clip = job.clips.create(number=1, title="Talk", start=1, end=4)
        self.assertContains(self.client.get(reverse("reels:detail", args=[job.uuid])), 'id="auto-speaker"')
        response = self.client.post(reverse("reels:picture_analysis", args=[job.uuid]),
                                    {"ranges": [[1000, 4000]]}, content_type="application/json")
        self.assertEqual(response.json()["state"], "queued")
        clip.effects["autoSpeaker"] = False
        clip.save()
        fx = render_options(job, [job.clips.get()])["clips"][0]["effects"]
        self.assertTrue(fx["autoLight"])
        self.assertFalse(fx["autoSpeaker"])

    def test_replay_retry_windows_survive_fresh_queries_and_stop_after_six(self):
        from .models import ReelJob
        from .health import channel_issues

        upload = self.queued()
        job = upload.job
        current = timezone.now()
        # Keep channel discovery independent of simulated elapsed time.
        self.monitor.next_check = current + timedelta(days=1)
        self.monitor.save(update_fields=["next_check"])
        for attempt, minutes in enumerate([15, 30, 60, 120, 360, 720], start=1):
            job.state, job.work_phase = "failed", "prepare"
            job.detail = automation.INCOMPLETE_RECORDING
            job.save()
            with patch("django.utils.timezone.now", return_value=current):
                automation.tick()
                automation.tick()
                upload.refresh_from_db()
                self.assertEqual(upload.state, "retrying")
                self.assertEqual(upload.download_retries, attempt)
                self.assertEqual(upload.next_attempt, current + timedelta(minutes=minutes))
                self.assertNotIn(f"upload-{upload.pk}-retrying", channel_issues())
                self.assertContains(self.client.get(reverse("reels:channel_detail", args=[self.monitor.pk])),
                                    f"Automatic retry {attempt} of 6")
            current = upload.next_attempt
            with patch("django.utils.timezone.now", return_value=current - timedelta(seconds=1)):
                automation.tick()
                job.refresh_from_db()
                self.assertEqual(job.state, "failed")
            with patch("django.utils.timezone.now", return_value=current):
                automation.tick()
                automation.retry_download(upload)
                job.refresh_from_db()
                self.assertEqual(job.state, "queued")
                self.assertEqual(ReelJob.objects.count(), 1)
        job.state, job.detail = "failed", automation.DOWNLOAD_FAILED
        job.save()
        with patch("django.utils.timezone.now", return_value=current):
            automation.tick()
            automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "failed")
        self.assertIn("6", channel_issues()[f"upload-{upload.pk}-failed"])
        self.assertFalse(upload.deliveries.exists())
        self.assertFalse(ShareLink.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_retry_can_pause_and_resume_without_overriding_review(self):
        upload = self.queued()
        job = upload.job
        upload.options["review"] = True
        upload.save()
        job.state, job.work_phase, job.detail = "failed", "prepare", automation.MISSING_TRACK
        job.save()
        automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "retrying")
        upload.next_attempt = timezone.now()
        upload.save()
        self.monitor.enabled = False
        self.monitor.save(update_fields=["enabled"])
        automation.tick()
        job.refresh_from_db()
        self.assertEqual(job.state, "failed")
        self.monitor.enabled = True
        self.monitor.save(update_fields=["enabled"])
        automation.tick()
        job.refresh_from_db()
        self.assertEqual(job.state, "queued")
        job.state = "saved"
        job.save()
        automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "review")
        self.assertFalse(upload.deliveries.exists())

    def test_manual_download_retry_cancels_future_attempt(self):
        upload = self.queued()
        job = upload.job
        job.state, job.work_phase, job.detail = "failed", "prepare", automation.DOWNLOAD_FAILED
        job.save()
        automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "retrying")
        automation.retry_upload(upload)
        automation.retry_download(upload)
        upload.refresh_from_db()
        self.assertEqual(upload.download_retries, 0)
        self.assertEqual(upload.state, "processing")
        self.assertEqual(upload.job.state, "queued")
        self.assertEqual(upload.job_id, job.pk)

    def test_recovered_download_delivers_once_on_original_batch(self):
        upload = self.queued()
        job = upload.job
        job.state, job.work_phase, job.detail = "failed", "prepare", automation.INCOMPLETE_RECORDING
        job.save()
        automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "retrying")
        upload.next_attempt = timezone.now()
        upload.save()
        automation.tick()
        recovered = self.saved()
        self.assertEqual(recovered.state, "publishing")
        self.assertEqual(recovered.job_id, job.pk)
        for _ in range(4):
            automation.tick()
        recovered.refresh_from_db()
        self.assertEqual(recovered.state, "sent")
        self.assertEqual(recovered.download_retries, 1)
        self.assertEqual(ShareLink.objects.count(), 1)
        self.assertEqual([msg.to for msg in mail.outbox], [[r] for r in self.options["recipients"]])

    def test_search_index_outage_does_not_block_channel_selection(self):
        from .jobs import engine

        upload = self.queued()
        job = upload.job
        with (patch("apps.reels.transcripts.prepare_selection", side_effect=OSError("cache busy")),
              patch("apps.reels.transcripts.index") as index,
              patch("apps.reels.jobs.subprocess.Popen") as launch,
              self.assertLogs("filebox", level="ERROR")):
            launch.return_value.__enter__.return_value.wait.return_value = 0
            engine(job, "more", {"monitored": True})
            index.assert_not_called()
            launch.assert_called_once()

    def test_partial_speech_survives_render_cleanup_and_only_complete_repair_is_published(self):
        import shutil
        from .transcripts import discover, document, index, library, prepare_selection, retain_selection

        job = self.queued().job
        job.media_digest, job.language = "same-recording", "hi"
        job.save()
        work = directory(job)
        (work / "sources").mkdir(parents=True)
        (work / "sources/video.mp4").write_bytes(b"source")
        prepare_selection(job, work)
        doc = document(job=job, language=job.language)
        doc.status = "failed"
        doc.save()
        speech = dict(digest=job.media_digest, language="hi", segments=[[20, 25, "अध्ययन"]], gaps=[[0, 20]])
        (work / "selection-speech.json").write_text(json.dumps(speech))
        retain_selection(job, work)
        retain_selection(job, work)
        shutil.rmtree(work)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "queued")
        self.assertFalse(doc.passages.exists())

        def repair(args, **kwargs):
            stage = args[-1]
            self.assertEqual(json.loads((stage / "selection-speech.json").read_text()), speech)
            self.assertFalse((stage / "transcript.json").exists())
            self.assertEqual(json.loads((stage / "options.json").read_text())["selection_digest"], job.media_digest)
            rows = [[0, 5, "प्रारम्भ"], *speech["segments"]]
            (stage / "indexed.json").write_text(json.dumps(dict(
                duration=27, provenance="whisper-hi-stable", segments=rows, phrases=rows
            )))

        with patch("apps.reels.transcripts.subprocess.run", side_effect=repair):
            index(doc)
        discover()
        doc.refresh_from_db()
        self.assertEqual(doc.status, "ready")
        self.assertEqual(doc.passages.count(), 2)
        self.assertFalse(list(library().glob(".repair-*.json")))

    def test_speech_wait_survives_worker_restart_and_sends_once_after_recovery(self):
        from .jobs import process_next, SPEECH_PENDING
        from .transcripts import document, prepare_selection, private_media, next_document, publish

        upload = self.queued()
        job = upload.job
        work = directory(job)
        (work / "sources").mkdir(parents=True)
        (work / "sources/video.mp4").write_bytes(b"source")
        (work / "meta.json").write_text(json.dumps(dict(title="Talk", duration=90, digest="version")))
        (work / "analysis-result.json").write_text('{"speech_pending":true}')

        def unavailable(current, action, options):
            if action == "more":
                prepare_selection(current, work)
                self.assertFalse(next_document())

        with patch("apps.reels.jobs.engine", side_effect=unavailable):
            self.assertTrue(process_next())
            upload.refresh_from_db()
            job.refresh_from_db()
            self.assertEqual((job.state, upload.state), ("queued", "processing"))
            self.assertEqual(job.detail, SPEECH_PENDING)
            self.assertGreater(upload.next_attempt, timezone.now())
            self.assertFalse(process_next())
            self.assertFalse(job.clips.exists())
            self.assertFalse(upload.deliveries.exists())
        doc = document(job=job, language=job.language)
        self.assertEqual(private_media(doc).read_bytes(), b"source")
        with patch("apps.reels.transcripts.index") as index:
            self.assertTrue(next_document())
            index.assert_called_once_with(doc)
        rows = [[0.1, 3.5, "The recording is available."]]
        publish(doc, {"phrases": rows, "segments": rows, "duration": 90, "provenance": "youtube-captions"})
        upload.refresh_from_db()
        self.assertLessEqual(upload.next_attempt, timezone.now())
        saved = self.saved()
        self.assertEqual(saved.job_id, job.pk)
        for _ in range(4):
            automation.tick()
        saved.refresh_from_db()
        self.assertEqual(saved.state, "sent")
        self.assertEqual(len(mail.outbox), len(self.options["recipients"]))

    def test_watchdog_detects_outage_even_when_worker_cannot_run(self):
        from . import health
        from types import SimpleNamespace
        import subprocess

        result = SimpleNamespace(stdout="active\ninactive\nactive\nactive\ninactive\n")
        with patch.object(health.subprocess, "run", side_effect=[result, subprocess.TimeoutExpired("test", 8)]), \
             patch.object(health, "urlopen", side_effect=TimeoutError), \
             patch.object(health.shutil, "disk_usage", return_value=SimpleNamespace(free=100)):
            self.assertEqual(set(health.infrastructure()), {"flowdrive-channels", "flowdrive-granth", "storage", "disk", "model"})

    def test_watchdog_ignores_live_paused_and_scheduled_uploads(self):
        from .health import channel_issues
        upload = self.scan()
        upload.created = timezone.now() - timedelta(hours=2)
        upload.save(update_fields=["created"])
        with patch.object(youtube, "video_status", return_value=("waiting", None)):
            automation.tick()
        self.assertFalse(channel_issues())
        upload.refresh_from_db()
        upload.state = "retrying"
        upload.next_attempt = timezone.now() + timedelta(hours=2)
        upload.save()
        self.assertFalse(channel_issues())
        upload.next_attempt = timezone.now() - timedelta(minutes=31)
        upload.save()
        self.assertTrue(channel_issues())
        self.monitor.enabled = False
        self.monitor.save(update_fields=["enabled"])
        self.assertFalse(channel_issues())

    @override_settings(REEL_ALERT_EMAIL="ops@example.org")
    @patch("apps.reels.health.infrastructure", return_value={})
    def test_critical_export_failure_alerted_once_and_cleared(self, _probe):
        from .health import check_health
        upload = self.queued()
        job = upload.job
        job.state, job.work_phase, job.detail = "failed", "export", "Rendering failed"
        job.save()
        automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "failed")
        self.assertTrue(check_health(dry_run=True))
        self.assertEqual(len(mail.outbox), 0)
        check_health()
        check_health()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["ops@example.org"])
        self.assertIn("Rendering failed", mail.outbox[0].body)
        self.assertIn("https://simandhar.net/flowdrive/reels/channels/", mail.outbox[0].body)
        self.assertNotIn("viewer@example.org", mail.outbox[0].body)
        self.assertFalse(upload.deliveries.exists())
        automation.retry_upload(upload)
        self.assertFalse(check_health())
        job.state = "failed"
        job.save()
        automation.tick()
        check_health()
        self.assertEqual(len(mail.outbox), 2)

    @override_settings(REEL_ALERT_EMAIL="ops@example.org")
    def test_alert_pending_when_relay_down_and_stale_scan_recovery(self):
        from .health import check_health

        self.monitor.last_checked = timezone.now() - timedelta(minutes=35)
        self.monitor.save(update_fields=["last_checked"])
        with patch("apps.reels.health.infrastructure", return_value={"model":"Model unavailable"}):
            with patch("django.core.mail.message.EmailMessage.send", side_effect=ConnectionResetError):
                with self.assertRaises(ConnectionResetError):
                    check_health()
        with patch("apps.reels.health.infrastructure", return_value={}):
            check_health()
            check_health()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Model unavailable", mail.outbox[0].body)
        self.assertIn("now cleared", mail.outbox[0].body)
        self.assertIn("no successful channel check", mail.outbox[0].body)

    @override_settings(REEL_ALERT_EMAIL="ops@example.org")
    @patch("apps.reels.health.infrastructure", return_value={})
    def test_uncertain_recipient_alert_never_resends_reels(self, _probe):
        from .health import check_health

        upload = self.saved()
        automation.advance(upload)
        upload.refresh_from_db()
        first, second = upload.deliveries.order_by("pk")
        automation.send_one(first)
        with patch("django.core.mail.message.EmailMessage.send", side_effect=ConnectionResetError):
            automation.send_one(second)
        for _ in range(2):
            automation.tick()
            check_health()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "failed")
        self.assertEqual(list(upload.deliveries.order_by("pk").values_list("state", flat=True)), ["sent", "uncertain"])
        self.assertEqual([msg.to for msg in mail.outbox], [[first.recipient], ["ops@example.org"]])
        self.assertIn("Connection interrupted", mail.outbox[-1].body)

    def test_unfinished_channel_topic_waits_for_editor_and_sends_no_mail(self):
        import json

        upload = self.queued()
        job = upload.job
        job.state = "preparing"
        job.save()
        def provisional(job, action, options):
            work = directory(job)
            work.mkdir(parents=True,exist_ok=True)
            if action == "prepare":
                (work/"meta.json").write_text(json.dumps(dict(title="Talk",duration=110,digest="hash")))
            elif action == "more":
                (work/"analysis-result.json").write_text(json.dumps({"clips":[dict(title="Open question",
                    start=3,end=97,center=50,needs_review=True)]}))
            else:
                self.fail(f"An incomplete reel reached {action}")
        with patch("apps.reels.jobs.engine",side_effect=provisional):
            prepare(job)
        job.refresh_from_db()
        self.assertEqual(job.state,"review")
        self.assertFalse(job.clips.get().included)
        upload.refresh_from_db()
        automation.advance(upload)
        upload.refresh_from_db()
        self.assertEqual(upload.state,"processing")
        self.assertIn("Review the ending",upload.detail)
        self.assertFalse(upload.deliveries.exists())
        self.assertFalse(ShareLink.objects.exists())

    def test_cleanup_cannot_delete_channel_transcript_while_indexing(self):
        from .transcripts import discover, document

        job = self.queued().job
        job.state = "preparing"
        job.save()

        def check_index(job, action, options):
            work = directory(job)
            work.mkdir(parents=True, exist_ok=True)
            if action == "prepare":
                meta = dict(title="Talk", duration=110, digest="recording-hash")
                (work / "meta.json").write_text(json.dumps(meta))
            elif action == "more":
                doc = document(job=job, language=job.language)
                doc.status = "indexing"
                doc.save()
                discover()
                doc.refresh_from_db()
                self.assertEqual(doc.status, "indexing")
                (work / "analysis-result.json").write_text('{"clips":[]}')
            else:
                self.fail(action)

        with patch("apps.reels.jobs.engine", side_effect=check_index):
            prepare(job)
        job.refresh_from_db()
        self.assertEqual(job.media_digest, "recording-hash")

    def saved(self, review=False, empty=False):
        upload = self.queued()
        if review:
            upload.options = {**upload.options, "review": True}
            upload.save()
        job = upload.job
        job.state = "preparing"
        job.save()

        def engine(job, action, options):
            import json

            work = directory(job)
            work.mkdir(exist_ok=True, parents=True)
            if action == "prepare":
                (work / "meta.json").write_text(
                    json.dumps({"title": "Talk", "duration": 45, "digest": "digest"})
                )
            elif action == "more":
                self.assertTrue(options["monitored"])
                (work / "analysis-result.json").write_text(
                    json.dumps(
                        {
                            "clips": []
                            if empty
                            else [
                                {
                                    "start": 2,
                                    "end": 21,
                                    "title": "One takeaway",
                                    "center": 50,
                                }
                            ]
                        }
                    )
                )
            elif action == "export":
                fx = options["clips"][0]["effects"]
                self.assertTrue(fx["autoLight"])
                self.assertTrue(fx["autoSpeaker"])
                (work / "reels").mkdir(exist_ok=True)
                (work / "reels/reel-01.final.mp4").write_bytes(b"fixture reel")

        with patch("apps.reels.jobs.engine", side_effect=engine):
            prepare(job)
            job.refresh_from_db()
            self.assertEqual(job.state, "empty" if empty else "approved")
            if not empty:
                self.assertEqual(job.clips.count(), 1)
                job.state = "rendering"
                job.save()
                export(job)
        upload.refresh_from_db()
        automation.advance(upload)
        upload.refresh_from_db()
        return upload

    def test_detect_render_publish_email_and_duplicate_recovery(self):
        upload = self.saved()
        automation.advance(upload)
        upload.refresh_from_db()
        automation.advance(upload)
        upload.refresh_from_db()
        self.assertEqual(upload.state, "sent")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(ShareLink.objects.count(), 1)
        link = ShareLink.objects.get()
        self.assertFalse(link.allow_download)
        self.assertGreater(link.expires_at, timezone.now() + timedelta(days=6))
        for msg in mail.outbox:
            self.assertEqual(len(msg.to), 1)
            self.assertIn("One takeaway (0:20)", msg.body)
            self.assertIn(f"https://simandhar.net/flowdrive/s/{link.token}/", msg.body)
        automation.advance(upload)
        self.assertEqual(len(mail.outbox), 2)
        self.client.logout()
        page = self.client.get(reverse("public_sharing:item", args=[link.token]))
        self.assertContains(page, "<video")
        self.assertNotContains(page, "public-file-download")
        download = reverse("public_sharing:download", args=[link.token, link.file.uuid])
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_email_link_offers_mp4_download_above_player_when_enabled(self):
        self.monitor.options["downloads"] = True
        self.monitor.save(update_fields=["options"])
        upload = self.saved()
        automation.advance(upload)
        upload.refresh_from_db()
        link = ShareLink.objects.get(pk=upload.links[0])
        self.client.logout()
        page = self.client.get(reverse("public_sharing:item", args=[link.token]), {"src": "channel-email"})
        download = reverse("public_sharing:download", args=[link.token, link.file.uuid]) + "?src=channel-email"
        self.assertContains(page, f'href="{download}" download')
        self.assertContains(page, "Download MP4", count=1)
        self.assertLess(page.content.index(b"Download MP4"), page.content.index(b"<video"))
        response = self.client.get(download)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), b"fixture reel")

    def test_automatic_workspace_publishes_the_monitors_rendered_reels(self):
        self.monitor.destination = None
        self.monitor.options["auto_folder"] = True
        self.monitor.save()
        upload = self.saved()
        automation.advance(upload)
        upload.refresh_from_db()
        automation.advance(upload)
        upload.refresh_from_db()
        self.assertEqual(upload.state, "sent")
        self.assertEqual(upload.job.workspace, "shared")
        link = ShareLink.objects.get()
        self.assertNotEqual(link.created_by_id, self.monitor.owner_id)
        self.assertEqual(link.created_by_id, upload.job.destination.owner_id)
        self.assertEqual(link.file_id, upload.job.clips.get().output_id)
        self.assertEqual({msg.to[0] for msg in mail.outbox}, set(self.options["recipients"]))

    def test_two_week_link_and_emailed_expiry(self):
        self.monitor.options["expiry"] = "14d"
        self.monitor.save(update_fields=["options"])
        edit = self.client.get(reverse("reels:channel_edit", args=[self.monitor.pk]))
        self.assertContains(edit, '<option value="14d" selected>14 days</option>', html=True)
        upload = self.saved()
        issued = timezone.now()
        expires = issued + timedelta(weeks=2)
        with patch("django.utils.timezone.now", return_value=issued):
            automation.advance(upload)
            upload.refresh_from_db()
            automation.advance(upload)
        link = ShareLink.objects.get()
        self.assertEqual(link.expires_at, expires)
        self.assertIn(f"Link expires {timezone.localtime(expires):%d %b %Y %H:%M %Z}", mail.outbox[0].body)
        self.client.logout()
        path = reverse("public_sharing:item", args=[link.token])
        with patch("django.utils.timezone.now", return_value=expires - timedelta(seconds=1)):
            self.assertEqual(self.client.get(path).status_code, 200)
        with patch("django.utils.timezone.now", return_value=expires):
            self.assertEqual(self.client.get(path).status_code, 410)

    def test_review_requires_owner_and_explicit_release(self):
        upload = self.saved(review=True)
        self.assertEqual(upload.state, "review")
        action = reverse("reels:channel_action", args=[self.monitor.pk])
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.post(
                action, {"action": "release", "upload": upload.pk}
            ).status_code,
            404,
        )
        self.assertFalse(ShareLink.objects.exists())
        self.client.force_login(self.user)
        self.client.post(action, {"action": "pause"})
        self.client.post(action, {"action": "release", "upload": upload.pk})
        upload.refresh_from_db()
        self.assertEqual(upload.state, "review")
        self.client.post(action, {"action": "resume"})
        self.client.post(action, {"action": "release", "upload": upload.pk})
        upload.refresh_from_db()
        self.assertEqual(upload.state, "publishing")

    def test_empty_and_live(self):
        upload = self.scan()
        with patch.object(youtube, "video_status", return_value=("waiting", None)):
            automation.advance(upload)
        upload.refresh_from_db()
        self.assertIsNone(upload.job)
        self.assertGreater(upload.next_attempt, timezone.now())
        upload = self.saved(empty=True)
        self.assertEqual(upload.state, "skipped")
        self.assertFalse(ShareLink.objects.exists())

    def test_mail_failure_only_retries_unsent_and_respects_revocation(self):
        upload = self.saved()
        automation.advance(upload)
        upload.refresh_from_db()
        deliveries = list(upload.deliveries.order_by("pk"))
        automation.send_one(deliveries[0])
        with patch(
            "django.core.mail.message.EmailMessage.send",
            side_effect=ConnectionResetError,
        ):
            automation.send_one(deliveries[1])
        self.assertEqual(upload.deliveries.get(pk=deliveries[1].pk).state, "uncertain")
        with self.assertRaises(ValueError):
            automation.advance(upload)
        upload.state = "failed"
        upload.save()
        with self.assertRaises(ValueError):
            automation.retry_upload(upload)
        automation.retry_upload(upload, confirm=True)
        upload.refresh_from_db()
        link = ShareLink.objects.get()
        link.is_active = False
        link.save()
        with self.assertRaisesRegex(ValueError, "revoked"):
            automation.advance(upload)
        self.assertEqual(len(mail.outbox), 1)
        link.is_active = True
        link.save()
        automation.advance(upload)
        upload.refresh_from_db()
        self.assertEqual(upload.state, "sent")
        self.assertEqual(len(mail.outbox), 2)

    def test_public_sharing_disabled(self):
        upload = self.saved()
        rules = SystemSettings.load()
        rules.public_sharing_enabled = False
        rules.save()
        with self.assertRaisesRegex(ValueError, "disabled"):
            automation.prepare_mail(upload)
        self.assertFalse(ShareLink.objects.exists())

    def test_channel_confirmation_and_form_scope(self):
        self.user.profile.reel_delivery_email = "default@example.org"
        self.user.profile.save(update_fields=["reel_delivery_email"])
        self.monitor.delete()
        url = reverse("reels:channel_new")
        head = ("Lectures", [(OLD, "Latest talk", self.date)])
        with patch.object(youtube, "resolve", return_value=(CHANNEL, *head)):
            response = self.client.post(
                url, {"action": "lookup", "channel": "@example"}
            )
        self.assertContains(response, "Latest talk")
        self.assertEqual(response.context["form"]["recipients"].value(), "default@example.org")
        data = {
            "action": "save",
            "proof": response.context["proof"],
            "count": 3,
            "template": "plain",
            "language": "hi",
            "expiry": "7d",
            "mode": "review",
            "recipients": "one@example.org, ONE@example.org",
        }
        with patch.object(youtube, "channel_head", return_value=head):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        monitor = ChannelAutomation.objects.get()
        self.assertEqual(monitor.anchors, [OLD])
        self.assertEqual(monitor.uploads.count(), 0)
        self.assertEqual(monitor.options["recipients"], ["one@example.org"])
        edit = self.client.get(reverse("reels:channel_edit", args=[monitor.pk]))
        self.assertEqual(edit.context["form"]["recipients"].value(), "one@example.org")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).context["form"]["recipients"].value(), "")
        self.client.force_login(self.user)
        self.assertContains(
            self.client.get(reverse("reels:channel_detail", args=[monitor.pk])),
            "Review before sending",
        )

    def test_long_outage_uses_history_and_future_only(self):
        first = (NEW, "latest", self.date)
        old_date = (self.monitor.created - timedelta(days=1)).isoformat()
        with (
            patch.object(youtube, "channel_head", return_value=("Talk", [first])),
            patch.object(
                youtube,
                "playlist_history",
                return_value=[
                    first,
                    ("c" * 11, "gap", self.date),
                    ("d" * 11, "old", old_date),
                ],
            ),
        ):
            _, _, rows = youtube.changes(self.monitor)
        self.assertEqual({row[0] for row in rows}, {NEW, "c" * 11})

    @override_settings(YOUTUBE_DATA_API_KEY="")
    def test_international_handle_and_legacy_channel_links(self):
        page = (
            '<link type="application/rss+xml" href="https://www.youtube.com/feeds/videos.xml?channel_id='
            + CHANNEL
            + '">'
        ).encode()
        for address in (
            "@ज्ञान",
            "https://www.youtube.com/c/Example/videos",
            "http://youtube.com/user/Example",
        ):
            with (
                patch.object(youtube, "read", return_value=page),
                patch.object(youtube, "channel_head", return_value=("A", [])),
            ):
                self.assertEqual(youtube.resolve(address), (CHANNEL, "A", []))
        with (
            patch.object(youtube, "read") as fetch,
            self.assertRaises(youtube.ChannelError),
        ):
            youtube.resolve("https://not-youtube.example/@channel")
        fetch.assert_not_called()

    @override_settings(YOUTUBE_DATA_API_KEY="unit-test")
    def test_data_api_pauses_live_and_rejects_private(self):
        video = {
            "snippet": {
                "channelId": CHANNEL,
                "liveBroadcastContent": "live",
                "publishedAt": self.date,
            },
            "status": {"privacyStatus": "public", "uploadStatus": "processed"},
        }
        player = {"microformat": {"playerMicroformatRenderer": {"canonicalUrl": youtube.YT + "/watch?v=" + NEW}}}
        with (patch.object(youtube, "api", return_value={"items": [video]}),
              patch.object(youtube, "watch_player", return_value=player) as watch):
            self.assertEqual(youtube.video_status(CHANNEL, NEW)[0], "waiting")
            watch.assert_not_called()
            video["snippet"]["liveBroadcastContent"] = "none"
            self.assertEqual(youtube.video_status(CHANNEL, NEW)[0], "ready")
            player["microformat"]["playerMicroformatRenderer"]["canonicalUrl"] = youtube.YT + "/shorts/" + NEW
            self.assertEqual(youtube.video_status(CHANNEL, NEW)[0], "short")
            video["status"]["privacyStatus"] = "private"
            self.assertEqual(youtube.video_status(CHANNEL, NEW)[0], "unavailable")

    @override_settings(YOUTUBE_DATA_API_KEY="")
    def test_monitor_skips_shorts_and_keeps_short_regular_videos(self):
        upload = self.scan()
        meta = {"canonicalUrl": youtube.YT + "/shorts/" + NEW}
        player = {"microformat": {"playerMicroformatRenderer": meta},
                  "videoDetails": {"videoId": NEW, "channelId": CHANNEL, "lengthSeconds": "45"},
                  "playabilityStatus": {"status": "OK"}}
        def watch_page(url):
            return ("ytInitialPlayerResponse = " + json.dumps(player) + ";").encode()

        with patch.object(youtube, "read", side_effect=watch_page):
            automation.tick()
            automation.tick()
            upload.refresh_from_db()
            self.assertEqual(upload.state, "skipped")
            self.assertIn("YouTube Short", upload.detail)
            self.assertIsNone(upload.job_id)
            self.assertFalse(upload.deliveries.exists())
            self.assertFalse(ShareLink.objects.exists())
            regular_id = "r" * 11
            player["videoDetails"]["videoId"] = regular_id
            meta["canonicalUrl"] = youtube.YT + "/watch?v=" + regular_id
            regular = self.monitor.uploads.create(video_id=regular_id, title="A quick talk #shorts", options=upload.options)
            automation.advance(regular)
            regular.refresh_from_db()
            self.assertEqual(regular.job.youtube_id, regular_id)

    @override_settings(YOUTUBE_DATA_API_KEY="")
    def test_unconfirmed_format_is_retried(self):
        upload = self.scan()
        player = {"videoDetails": {"videoId": NEW, "channelId": CHANNEL}, "playabilityStatus": {"status": "OK"},
                  "microformat": {"playerMicroformatRenderer": {"canonicalUrl": youtube.YT + "/shorts/" + OLD}}}
        with patch.object(youtube, "read", return_value=("ytInitialPlayerResponse = " + json.dumps(player)).encode()):
            automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "detected")
        self.assertIsNone(upload.job_id)
        self.assertGreater(upload.next_attempt, timezone.now())

    def test_transient_youtube_failure_retries_the_same_upload(self):
        upload = self.scan()
        with patch.object(
            youtube,
            "video_status",
            side_effect=youtube.ChannelError("Waiting for YouTube"),
        ):
            automation.tick()
        upload.refresh_from_db()
        self.assertEqual(upload.state, "detected")
        self.assertGreater(upload.next_attempt, timezone.now())
        self.assertIsNone(upload.job)
