import tempfile
from pathlib import Path
from unittest.mock import patch

from .test_support import studio_user
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.files.models import File, Folder
from apps.files.services.storage import QuotaExceeded
from apps.sharing.models import SharePermission

from .access import default_destination, eligible, remember_channel, writable, youtube_recording
from .jobs import import_clip, process_next
from .models import ReelClip, ReelJob
from .views import clock, parse_time


class ReelIntegrationTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(
            override_settings(FILEBOX_STORAGE_ROOT=self.root / "storage", REEL_WORK_ROOT=self.root / "work")
        )
        self.owner = studio_user("reel-owner")
        self.editor = studio_user("reel-editor")
        self.folder = Folder.objects.create(name="Recordings", owner=self.owner)
        self.source = File.objects.create(
            folder=self.folder,
            owner=self.owner,
            display_name="talk.mp4",
            extension="mp4",
            storage_path="aa/source",
            stored_name="source",
            checksum="abc",
            size=0,
            mime_type="video/mp4",
        )
        self.grant = SharePermission.objects.create(
            folder=self.folder, shared_by=self.owner, shared_with=self.editor, permission="editor"
        )
        self.job = ReelJob.objects.create(
            creator=self.editor,
            source=self.source,
            source_checksum="abc",
            destination=self.folder,
            state=ReelJob.State.REVIEW,
            title="Talk",
            duration=100,
        )
        self.clip = ReelClip.objects.create(job=self.job, number=1, title="Reviewed", start=5, end=30)
        self.client.force_login(self.editor)

    def approval(self, **fields):
        data = {
            "include": "on",
            "title": "Approved",
            "start": "0:02.30",
            "end": "0:12.5",
            "center": "35",
            "cover": "0.8",
        }
        data.update(fields)
        return self.client.post(
            reverse("reels:approve", args=[self.job.uuid]),
            {"clip-1-" + key: value for key, value in data.items()},
        )

    def test_youtube_is_default_and_file_shortcut_preserves_selection(self):
        url = reverse("reels:studio")
        self.assertEqual(self.client.get(url).context["mode"], "youtube")
        context = self.client.get(url, {"source": self.source.uuid}).context
        self.assertEqual((context["mode"], context["selected"]), ("file", self.source))

    def test_manual_creation_uses_empty_reels_and_only_renders_selected_passages(self):
        import json
        from .editing import editor_row
        from .jobs import directory, prepare

        setup = reverse("reels:studio")
        result = self.client.post(setup, dict(mode="file", source=self.source.uuid, destination=self.folder.uuid,
                                              creation="manual", count=2, topic="stale automatic topic"))
        job = ReelJob.objects.get(workflow="manual")
        self.assertRedirects(result, reverse("reels:detail", args=[job.uuid]))
        self.assertEqual((job.topic, job.requested), ("", 2))
        source = self.root / "storage" / self.source.storage_path
        source.parent.mkdir(parents=True)
        source.touch()
        work = directory(job)
        work.mkdir(parents=True)
        (work / "meta.json").write_text(json.dumps({"duration": 90, "title": "Talk"}))
        with patch("apps.reels.jobs.engine") as media:
            prepare(job)
            self.assertEqual([call.args[1] for call in media.call_args_list], ["prepare"])
        job.refresh_from_db()
        self.assertEqual(job.state, "review")
        self.assertEqual(list(job.analyses.values_list("kind", flat=True)), ["overview"])
        rows = [editor_row(c) for c in job.clips.all()]
        self.assertEqual([(c["included"], c["ranges"]) for c in rows], [(False, []), (False, [])])
        url = reverse("reels:edits", args=[job.uuid])
        def save(action, revision):
            return self.client.post(url, dict(action=action, revision=revision, clips=rows), content_type="application/json")
        self.assertEqual(save("render", 0).status_code, 400)
        rows[0].update(included=True, ranges=[[12000, 17000], [28000, 32500]])
        self.assertEqual(save("draft", 0).status_code, 200)
        ReelJob.objects.filter(pk=job.pk).update(state="preparing")
        with patch("apps.reels.jobs.engine"):
            prepare(job)
        self.assertEqual([c.kept for c in job.clips.all()], [rows[0]["ranges"], []])
        self.assertFalse(job.analyses.filter(kind="initial").exists())
        self.assertEqual(save("render", 1).status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.state, "approved")
        self.assertEqual(job.clips.get(included=True).kept, rows[0]["ranges"])
        self.assertFalse(job.analyses.filter(kind="cutcheck").exists())

    def test_manual_youtube_and_existing_automatic_default(self):
        import json
        from .jobs import directory, prepare

        url = reverse("reels:studio")
        body = dict(mode="youtube", url="https://youtu.be/jNQXAC9IVRw?t=15", destination="personal")
        self.assertEqual(self.client.post(url, {**body, "creation": "unknown"}).status_code, 400)
        self.assertEqual(self.client.post(url, {**body, "creation": "manual", "count": 11}).status_code, 400)
        self.assertEqual(self.client.post(url, {**body, "creation": "manual"}).status_code, 302)
        self.assertEqual(self.client.post(url, body).status_code, 302)
        jobs = ReelJob.objects.filter(youtube_id="jNQXAC9IVRw").order_by("pk")
        self.assertEqual(list(jobs.values_list("workflow", "requested", "hint")), [("manual", 1, 15), ("", 3, 15)])
        for job in jobs:
            work = directory(job)
            work.mkdir(parents=True)
            (work / "meta.json").write_text(json.dumps({"duration": 180, "title": "Recording", "digest": "v1"}))
            with patch("apps.reels.jobs.engine"):
                prepare(job)
            first = job.clips.get(number=1)
            self.assertEqual(first.start, 15)
            self.assertEqual(first.kept, [] if job.workflow == "manual" else [[15000, 135000]])
            self.assertEqual(job.analyses.filter(kind="initial").exists(), job.workflow != "manual")

    def test_channel_folders_follow_identity_across_names_and_owners(self):
        first_id = "UC" + "a" * 22
        second_id = "UC" + "b" * 22
        remember_channel("a" * 11, first_id, "Lecture Channel")
        remember_channel("b" * 11, second_id, "Lecture Channel")
        first = default_destination(self.owner, None, "Part 1", "a" * 11)
        second = default_destination(self.owner, None, "Part 1", "b" * 11)
        self.assertEqual([f.name for f in first.breadcrumbs()], ["Reels", "Lecture Channel", "Part 1"])
        self.assertNotEqual(first.parent_id, second.parent_id)
        remember_channel("c" * 11, first_id, "Renamed channel")
        again = default_destination(self.owner, None, "Part 2", "c" * 11)
        self.assertEqual(first.parent_id, again.parent_id)
        other = default_destination(self.editor, None, "Part 1", "a" * 11)
        self.assertNotEqual(first.parent_id, other.parent_id)
        self.assertEqual(default_destination(self.owner, self.source, "Talk").parent.name, "Reels")

    def test_clock_and_youtube(self):
        for sec in [0, 0.25, 17, 60, 3660.75]:
            self.assertEqual(parse_time(clock(sec)), sec)
        key = "jNQXAC9IVRw"
        for url in [
            f"https://youtu.be/{key}?t=3s",
            f"https://www.youtube.com/watch?v={key}&t=3",
            f"https://m.youtube.com/shorts/{key}?t=3",
        ]:
            self.assertEqual(youtube_recording(url), (key, 3))
        for url in [
            "https://youtube.com.evil.example/watch?v=" + key,
            "https://example.com/" + key,
            "https://youtube.com/playlist?list=x",
            "https://youtu.be/short",
        ]:
            with self.assertRaises(ValidationError):
                youtube_recording(url)

    def test_shared_tree_and_viewer(self):
        self.assertTrue(eligible(self.editor, self.source))
        self.assertTrue(writable(self.editor, self.source, self.folder))
        outside = Folder.objects.create(name="Private", owner=self.editor)
        self.assertFalse(writable(self.editor, self.source, outside))
        body = dict(mode="file", source=self.source.uuid, destination=outside.uuid)
        self.assertEqual(self.client.post(reverse("reels:studio"), body).status_code, 400)
        self.grant.permission = "viewer"
        self.grant.save()
        self.assertFalse(eligible(self.editor, self.source))
        self.assertEqual(self.client.get(reverse("reels:source", args=[self.job.uuid])).status_code, 403)
        self.assertEqual(self.approval().status_code, 403)

    def test_other_account_cannot_read_batch(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("reels:detail", args=[self.job.uuid])).status_code, 404)

    def test_validation_and_idempotent_approval(self):
        for invalid in [dict(end="0:01"), dict(center="nan"), dict(cover="15"), dict(title="")]:
            self.assertEqual(self.approval(**invalid).status_code, 400)
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ReelJob.State.REVIEW)
        self.assertEqual(self.approval().status_code, 302)
        self.assertEqual(self.approval(title="Second submission").status_code, 302)
        self.clip.refresh_from_db()
        self.assertEqual((self.clip.title, self.clip.start, self.clip.cover), ("Approved", 2.3, 0.8))

    def test_source_preview_range(self):
        work = self.root / "work" / str(self.job.uuid) / "sources"
        work.mkdir(parents=True)
        (work / "video.mp4").write_bytes(b"0123456789")
        url = reverse("reels:source", args=[self.job.uuid])
        for value, expected in [("bytes=3-4", b"34"), ("bytes=-3", b"789"), ("bytes=8-", b"89")]:
            r = self.client.get(url, HTTP_RANGE=value)
            self.assertEqual(r.status_code, 206)
            self.assertEqual(b"".join(r.streaming_content), expected)
        self.assertEqual(self.client.get(url, HTTP_RANGE="bytes=20-24").status_code, 416)

    def test_retry_import_quota_and_ownership(self):
        file = self.root / "render.mp4"
        file.write_bytes(b"approved bytes")
        profile = self.owner.profile
        profile.storage_quota = 1
        profile.save()
        with self.assertRaises(QuotaExceeded):
            import_clip(self.job, self.clip, file)
        self.assertFalse(File.objects.filter(stored_name=self.clip.output_key).exists())
        profile.storage_quota = 100
        profile.save()
        # Simulate a crash after writing bytes, before committing file metadata.
        key = str(self.clip.output_key)
        orphan = self.root / "storage" / key[:2] / key
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"partial")
        import_clip(self.job, self.clip, file)
        import_clip(self.job, self.clip, file)
        self.clip.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual(self.clip.output.owner, self.owner)
        self.assertEqual(self.clip.output.folder, self.folder)
        self.assertEqual(profile.storage_used, len(b"approved bytes"))
        self.assertEqual(orphan.read_bytes(), b"approved bytes")
        self.assertEqual(File.objects.filter(folder=self.folder, display_name="Reviewed.mp4").count(), 1)

    def test_revoked_shared_access_before_save(self):
        self.grant.delete()
        path = self.root / "clip.mp4"
        path.write_bytes(b"bytes")
        with self.assertRaises(PermissionDenied):
            import_clip(self.job, self.clip, path)
        self.assertFalse(ReelClip.objects.filter(output__isnull=False).exists())

    def test_source_version_change(self):
        self.source.checksum = "new"
        self.source.save()
        self.assertEqual(self.approval().status_code, 403)

    def test_failed_batch_can_retry(self):
        self.job.state = ReelJob.State.QUEUED
        self.job.save()
        with patch("apps.reels.jobs.prepare", side_effect=ValueError("No speech detected.")):
            self.assertTrue(process_next())
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ReelJob.State.FAILED)
        self.assertIn("No speech", self.job.detail)
        self.job.clips.all().delete()
        self.client.post(reverse("reels:retry", args=[self.job.uuid]))
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ReelJob.State.QUEUED)

    def test_batch_status_reads_only_owned_jobs_without_scheduling(self):
        url = reverse("reels:batch_status")
        for _ in range(2):
            row = self.client.get(url, {"id": self.job.uuid}).json()["batches"][0]
            self.assertEqual(row["state"], "review")
            self.assertIn("more", row["actions"])
            self.client.get(reverse("reels:editor_status", args=[self.job.uuid]))
        self.assertFalse(self.job.analyses.exists())
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(url, {"id": self.job.uuid}).json()["batches"], [])
        self.assertEqual(self.client.get(url, {"id": "invalid"}).status_code, 400)

    def test_return_to_draft_and_stale_actions(self):
        from .batches import change
        self.approval()
        job = change(self.editor, self.job.uuid, "draft", "approved")
        self.assertEqual((job.state, job.revision), ("review", 1))
        with self.assertRaises(ValidationError):
            change(self.editor, job.uuid, "cancel", "approved")
        ReelJob.objects.filter(pk=job.pk).update(state="approved", work_phase="export")
        with self.assertRaises(ValidationError):
            change(self.editor, job.uuid, "draft", "approved")

    def test_cancel_during_export_preserves_imports_and_archive_lineage(self):
        from .batches import change
        from .jobs import AnalysisEnded
        self.job.state = "rendering"
        self.job.save()
        output = self.root / "render.mp4"
        output.write_bytes(b"saved output")
        import_clip(self.job, self.clip, output)
        another = self.job.clips.create(number=2, title="Pending", start=40, end=60)
        change(self.editor, self.job.uuid, "cancel", "rendering")
        with self.assertRaises(AnalysisEnded):
            import_clip(self.job, another, output)
        self.assertTrue(process_next())
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, "cancelled")
        with self.assertRaises(ValidationError):
            change(self.editor, self.job.uuid, "delete", "cancelled")
        change(self.editor, self.job.uuid, "archive", "cancelled")
        self.clip.refresh_from_db()
        self.assertEqual(self.clip.output.reel_clip.pk, self.clip.pk)
        self.assertTrue((self.root / "storage" / self.clip.output.storage_path).is_file())
        self.assertFalse(self.client.get(reverse("reels:studio")).context["jobs"].object_list)
        self.assertEqual(len(self.client.get(reverse("reels:studio"), {"archived":1}).context["jobs"]), 1)

    def test_delete_requires_confirmation_then_worker_removes_scratch(self):
        from .jobs import directory
        url = reverse("reels:batch_action", args=[self.job.uuid])
        work = directory(self.job)
        work.mkdir(parents=True)
        (work / "preview").touch()
        data = {"action": "delete", "state": "review"}
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(self.client.get(url, data).status_code, 200)
        self.assertEqual(self.client.post(url, dict(data, confirm="yes")).status_code, 302)
        self.assertTrue(process_next())
        self.assertFalse(work.exists())
        self.assertFalse(ReelJob.objects.filter(pk=self.job.pk).exists())
        self.assertTrue(File.objects.filter(pk=self.source.pk).exists())

    def test_followups_replayed_and_distinct_across_requests(self):
        import json
        import uuid
        from .batches import start_followup
        from .jobs import directory
        self.job.analyses.create(kind="initial",revision=0,status="done",result={"clips":[{"start":1,"end":10}]})
        data = {"submission": str(uuid.uuid4()), "count":"3", "topic":"New"}
        first = start_followup(self.editor, self.job.uuid, data)
        self.assertEqual(start_followup(self.editor, self.job.uuid, data).pk, first.pk)
        second = start_followup(self.editor, self.job.uuid, dict(data, submission=str(uuid.uuid4())))
        source = self.root / "storage" / self.source.storage_path
        source.parent.mkdir(parents=True)
        source.touch()
        def media(job, action, options):
            work = directory(job)
            work.mkdir(exist_ok=True, parents=True)
            if action == "prepare":
                (work/"meta.json").write_text(json.dumps({"duration":100,"title":"Talk"}))
            else:
                plans = [dict(title="Repeat", start=2, end=8, center=50),
                         dict(title="New", start=30, end=45, center=50)]
                (work/"analysis-result.json").write_text(json.dumps({"clips":plans}))
        with patch("apps.reels.jobs.engine", side_effect=media):
            self.assertTrue(process_next())
            self.assertTrue(process_next())
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.state,first.clips.get().kept),("review",[[30000,45000]]))
        self.assertIn("1 of 3",first.detail)
        self.assertEqual((second.state,second.clips.count()),("empty",0))
        self.grant.delete()
        with self.assertRaises(PermissionDenied):
            start_followup(self.editor, self.job.uuid, dict(data, submission=str(uuid.uuid4())))

    def test_worker_acknowledges_cancellation_while_subprocess_is_running(self):
        import signal
        import subprocess
        from .batches import change
        from .jobs import AnalysisEnded, engine
        self.job.state = "rendering"
        self.job.save()
        def request_cancel(timeout):
            change(self.editor, self.job.uuid, "cancel", "rendering")
            raise subprocess.TimeoutExpired("engine", timeout)
        with patch("apps.reels.jobs.subprocess.Popen") as launch, patch("apps.reels.jobs.os.killpg") as kill:
            proc = launch.return_value.__enter__.return_value
            proc.wait.side_effect = request_cancel
            proc.poll.return_value = None
            with self.assertRaises(AnalysisEnded):
                engine(self.job, "export", {})
            kill.assert_called_once_with(proc.pid, signal.SIGKILL)
        self.assertTrue(process_next())
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, "cancelled")

    def test_legacy_youtube_followup_requires_explicit_version_choice(self):
        import uuid
        from .batches import start_followup
        self.job.source = None
        self.job.youtube_id = "abcdefghijk"
        self.job.save()
        data = {"submission": str(uuid.uuid4()), "count": "1"}
        with self.assertRaises(ValidationError):
            start_followup(self.editor, self.job.uuid, data)
        child = start_followup(self.editor, self.job.uuid, dict(data, current_version="on"))
        self.assertEqual(child.youtube_id, self.job.youtube_id)
