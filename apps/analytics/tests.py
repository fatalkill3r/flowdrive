from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.activity.models import Activity
from apps.audit.models import AuditEvent
from apps.files.models import File, Folder
from apps.reels.models import ReelJob
from apps.reels.test_support import studio_user
from apps.sharing.models import ShareLink

from .events import reel_event
from .models import AudienceDay, AudienceVisit, NetworkPolicy, NetworkSample


class AnalyticsTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(FILEBOX_STORAGE_ROOT=folder))
        (folder / "fixture").write_bytes(b"x" * 20)
        self.owner = studio_user("creator")
        self.admin = get_user_model().objects.get(is_superuser=True)
        self.folder = Folder.objects.create(owner=self.owner, name="My project")
        self.job = ReelJob.objects.create(
            creator=self.owner,
            workspace="personal",
            destination=self.folder,
            title="Talk",
            state="saved",
        )
        self.clip = self.job.clips.create(
            number=1, title="Reel", start=0, end=10, effects={}, saved_at=timezone.now()
        )
        self.file = File.objects.create(
            owner=self.owner,
            folder=self.folder,
            display_name="Reel.mp4",
            stored_name=str(self.clip.output_key),
            storage_path="fixture",
            extension="mp4",
            mime_type="video/mp4",
            size=20,
        )
        self.clip.output = self.file
        self.clip.save()
        self.link = ShareLink.objects.create(
            created_by=self.owner, file=self.file, allow_download=True
        )
        self.url = reverse("public_sharing:item", args=[self.link.token])
        self.download = reverse(
            "public_sharing:download", args=[self.link.token, self.file.uuid]
        )

    def play(self, ticket, ranges):
        return self.client.post(
            reverse("analytics:playback"),
            {"ticket": ticket, "ranges": ranges},
            content_type="application/json",
        )

    def test_view_threshold_seek_resume_replay_and_revocation(self):
        page = self.client.get(self.url)
        ticket = page.context["reel_visit"]
        self.assertEqual(self.play(ticket, [[0, 2000], [8500, 9000]]).status_code, 204)
        self.assertEqual(AudienceDay.objects.get().views, 0)
        self.play(ticket, [[0, 2500], [8500, 9500]])
        self.play(ticket, [[0, 2500], [8500, 9500]])
        self.play(ticket, [[0, 8000], [8500, 10000]])
        row = AudienceDay.objects.get()
        self.assertEqual(
            (row.opens, row.views, row.viewers, row.completed, row.watched_ms),
            (1, 1, 1, 1, 9500),
        )
        self.assertEqual(self.play(ticket, [[0, 60000]]).status_code, 400)
        self.link.is_active = False
        self.link.save()
        self.assertEqual(self.play(ticket, [[0, 10000]]).status_code, 404)
        self.assertEqual(self.client.get(self.url).status_code, 410)

    def test_download_range_bots_permissions_and_zip(self):
        self.client.head(self.url)
        self.client.get(self.url, HTTP_USER_AGENT="Twitterbot")
        self.client.get(
            reverse("public_sharing:preview", args=[self.link.token, self.file.uuid]),
            HTTP_RANGE="bytes=0-2",
        ).close()
        self.assertFalse(AudienceDay.objects.exists())
        self.client.get(self.download).close()
        self.client.get(self.download).close()
        self.assertEqual(AudienceDay.objects.get().downloads, 1)
        self.link.allow_download = False
        self.link.save()
        self.assertEqual(self.client.get(self.download).status_code, 404)
        share = ShareLink.objects.create(
            created_by=self.owner, folder=self.folder, allow_download=True
        )
        self.client.get(
            reverse("public_sharing:folder_zip", args=[share.token])
        ).close()
        self.assertEqual(AudienceDay.objects.get(source="folder").zip_downloads, 1)
        self.assertEqual(AudienceDay.objects.get(source="folder").views, 0)

    def test_workspace_reports_user_attribution_and_export(self):
        self.client.force_login(self.owner)
        self.client.get(reverse("files:preview", args=[self.file.uuid]))
        self.client.get(reverse("files:download", args=[self.file.uuid])).close()
        Activity.objects.create(user=self.owner, action="public_access")
        Activity.objects.create(
            user=self.owner, action="upload", metadata={"reel_job": str(self.job.uuid)}
        )
        reel_event(self.job, "REEL_DRAFT_SAVED", self.owner)
        reel_event(self.job, "REEL_RENDER_FINISHED", seconds=5, request_seconds=8)
        u = reverse("analytics:users")
        self.assertEqual(self.client.get(u).status_code, 403)
        resp = self.client.get(reverse("analytics:reels"))
        self.assertEqual(
            (
                resp.context["created"],
                resp.context["totals"]["downloads"],
                resp.context["average_render"],
            ),
            (1, 1, 5),
        )
        detail = reverse("analytics:reel", args=[self.clip.output_key])
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.client.force_login(studio_user("outsider"))
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("analytics:reels")).context["created"], 0
        )
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(u), "creator")
        timeline = self.client.get(reverse("analytics:user", args=[self.owner.pk]))
        self.assertEqual(timeline.context["counts"]["actions"], 4)
        self.assertContains(timeline, "Reel draft saved")
        self.assertIn("creator", self.client.get(u, {"format": "csv"}).content.decode())
        self.assertEqual(
            self.client.get(
                reverse("analytics:reels"), {"sort": "downloads", "format": "csv"}
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get(detail, {"format": "csv"}).status_code, 200)

    def test_public_folder_ticket_cannot_follow_a_removed_file_or_other_browser(self):
        share = ShareLink.objects.create(created_by=self.owner, folder=self.folder)
        page = self.client.get(
            reverse("public_sharing:preview_page", args=[share.token, self.file.uuid])
        )
        ticket = page.context["reel_visit"]
        from django.test import Client

        self.assertEqual(
            Client()
            .post(
                reverse("analytics:playback"),
                {"ticket": ticket, "ranges": [[0, 4000]]},
                content_type="application/json",
            )
            .status_code,
            404,
        )
        self.file.folder = None
        self.file.save()
        self.assertEqual(self.play(ticket, [[0, 4000]]).status_code, 404)

    @override_settings(
        ANALYTICS_TRUSTED_PROXIES=["10.0.0.1/32"], ANALYTICS_COUNTRY_HEADER="X-Country"
    )
    def test_network_opt_in_proxy_and_retention(self):
        params = {
            "REMOTE_ADDR": "10.0.0.1",
            "HTTP_X_FORWARDED_FOR": "1.1.1.1, 8.8.8.8",
            "HTTP_X_COUNTRY": "IN",
        }
        self.client.get(self.url, **params)
        self.assertFalse(NetworkSample.objects.exists())
        self.assertEqual(AudienceDay.objects.get().country, "IN")
        NetworkPolicy.objects.create(pk=1, enabled=True)
        self.client.get(self.url, **params)
        self.assertEqual(NetworkSample.objects.get().address, "8.8.8.8")
        NetworkSample.objects.update(at=timezone.now() - timedelta(days=8))
        AudienceVisit.objects.update(day=timezone.localdate() - timedelta(days=100))
        call_command("prune_reel_analytics")
        self.assertFalse(NetworkSample.objects.exists())
        self.assertFalse(AudienceVisit.objects.exists())
        self.assertTrue(AudienceDay.objects.exists())
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("analytics:network")).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("analytics:network")).status_code, 200)
        self.assertTrue(
            AuditEvent.objects.filter(event_type="ANALYTICS_NETWORK_VIEWED").exists()
        )

    def test_automated_outputs_separate_from_creator_activity_and_shared_editor(self):
        from apps.reels.models import ChannelAutomation

        monitor = ChannelAutomation.objects.create(
            owner=self.owner, channel_id="UC" + "a" * 22, name="Test channel"
        )
        monitor.uploads.create(
            video_id="a" * 11, title="Source", options={}, job=self.job
        )
        self.client.force_login(self.admin)
        report = self.client.get(reverse("analytics:reels"), {"origin": "automation"})
        self.assertEqual(
            (report.context["automated"], report.context["manual"]), (1, 0)
        )
        detail = self.client.get(reverse("analytics:user", args=[self.owner.pk]))
        self.assertEqual(detail.context["counts"]["actions"], 0)
        other = studio_user("collaborator")
        self.folder.studio_root = "shared"
        self.folder.save()
        self.job.workspace = "shared"
        self.job.youtube_id = "a" * 11
        self.job.save()
        self.client.force_login(other)
        url = reverse("analytics:reel", args=[self.clip.output_key])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.file.folder = None
        self.file.save()
        self.assertEqual(self.client.get(url).status_code, 404)
