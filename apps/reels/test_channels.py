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
        with patch.object(youtube, "api", return_value={"items": [video]}):
            self.assertEqual(youtube.video_status(CHANNEL, NEW)[0], "waiting")
            video["snippet"]["liveBroadcastContent"] = "none"
            self.assertEqual(youtube.video_status(CHANNEL, NEW)[0], "ready")
            video["status"]["privacyStatus"] = "private"
            self.assertEqual(youtube.video_status(CHANNEL, NEW)[0], "unavailable")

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
