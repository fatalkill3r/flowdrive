from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.files.models import File, Folder
from apps.sharing.models import ShareLink
from apps.sharing.services.permissions import can_edit
from .access import default_destination, require_access
from .editing import editor_row
from .models import ReelJob
from .test_support import studio_user


class WorkspaceTests(TestCase):
    def setUp(self):
        self.creator = studio_user("alice")
        self.editor = studio_user("bob")
        self.outside = get_user_model().objects.create_user("outsider")
        self.client.force_login(self.creator)

    def test_shared_reels_in_my_files_for_members_and_owner(self):
        home = reverse("files:root")
        shortcut = reverse("reels:workspace", args=["shared"])
        # A newly allowed member can open the common folder even before its first use.
        self.assertContains(self.client.get(home), f'href="{shortcut}"', count=2)
        opened = self.client.get(shortcut, follow=True)
        root = Folder.objects.get(studio_root="shared")
        shared_url = reverse("sharing:folder", args=[root.uuid])
        self.assertRedirects(opened, shared_url)
        personal = Folder.objects.create(owner=self.creator, name="Shared Reels")
        created = self.client.post(reverse("files:create_folder"), {"name":"Lectures", "folder_uuid": root.uuid})
        self.assertRedirects(created, shared_url)
        directory = root.children.get(name="Lectures")
        self.client.force_login(self.editor)
        Folder.objects.bulk_create([Folder(owner=self.editor, name=f"Folder {n}") for n in range(28)])
        home_page = self.client.get(home, {"sort":"name", "direction":"desc", "per_page":25})
        self.assertEqual(home_page.context["page"].object_list[0][0], "shared_workspace")
        self.assertContains(home_page, f'href="{shortcut}"', count=2)  # List and grid
        self.assertNotContains(home_page, str(personal.uuid))
        self.assertNotContains(self.client.get(home, {"page":2, "per_page":25}), f'href="{shortcut}"')
        self.assertRedirects(self.client.get(shortcut), shared_url)
        child_page = self.client.get(reverse("sharing:folder", args=[directory.uuid]))
        self.assertContains(child_page, f'href="{shared_url}">Shared Reels</a>')

        self.client.force_login(root.owner)
        rows = self.client.get(home).context["page"].object_list
        self.assertEqual(rows[0], ("folder", root))
        self.assertEqual(rows.count(("folder", root)), 1)
        self.assertNotIn(("shared_workspace", None), rows)

        self.editor.groups.clear()
        for user in (self.editor, self.outside):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(home), f'href="{shortcut}"')
            self.assertEqual(self.client.get(shortcut).status_code, 403)
            self.assertEqual(self.client.get(shared_url).status_code, 404)

    def make(self, scope="shared"):
        res = self.client.post(reverse("reels:studio"), {
            "url": "https://youtu.be/abcdefghijk", "destination": scope, "mode": "youtube", "count": 1,
        })
        self.assertEqual(res.status_code, 302)
        job = ReelJob.objects.latest("pk")
        self.assertEqual(job.workspace, scope or "shared")
        job.destination = default_destination(self.creator, None, "Recording", job.youtube_id, workspace=job.workspace)
        job.state, job.auto_folder, job.duration = "review", False, 60
        job.save()
        clip = job.clips.create(number=1, title="Test", start=1, end=18)
        return job, clip

    def test_edit_render_privacy_conflict_and_revocation(self):
        team, clip = self.make("")
        private, _ = self.make("personal")
        self.assertNotEqual(team.destination_id, private.destination_id)
        self.client.force_login(self.editor)
        self.assertTrue(can_edit(self.editor, team.destination))
        self.assertFalse(can_edit(self.editor, private.destination))
        detail = lambda j: reverse("reels:detail", args=[j.uuid])
        self.assertContains(self.client.get(detail(team)), "Created by alice")
        self.assertEqual(self.client.get(detail(private)).status_code, 404)
        url = reverse("reels:edits", args=[team.uuid])
        row = editor_row(clip)
        row["title"] = "Edited together"
        data = dict(action="draft", revision=0, clips=[row])
        self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 200)
        self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 409)
        data.update(revision=1, action="render")
        self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 200)
        team.refresh_from_db()
        self.assertEqual((team.state,team.last_editor), ("approved",self.editor))
        self.editor.groups.clear()
        self.assertEqual(self.client.get(detail(team)).status_code, 403)
        self.assertEqual(self.client.get(reverse("sharing:folder", args=[team.destination.uuid])).status_code, 404)
        self.client.force_login(self.outside)
        self.assertEqual(self.client.get(reverse("reels:studio")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("files:root")), 'href="'+reverse("reels:studio")+'"')

    def test_promotion_preserves_file_and_share_and_rejects_restricted_source(self):
        job, clip = self.make("personal")
        output = File.objects.create(owner=self.creator,folder=job.destination,stored_name=str(clip.output_key),
            storage_path="aa/test",display_name="result.mp4",mime_type="video/mp4",size=123,checksum="test",extension="mp4")
        clip.output = output
        clip.save()
        link = ShareLink.objects.create(file=output, created_by=self.creator)
        self.assertEqual(self.client.post(reverse("reels:share_batch", args=[job.uuid])).status_code, 302)
        job.refresh_from_db()
        output.refresh_from_db()
        self.assertEqual((job.workspace,output.folder_id), ("shared",job.destination_id))
        self.assertEqual(ShareLink.objects.get(token=link.token).file_id,output.pk)
        source = File.objects.create(owner=self.creator,stored_name="private-video",display_name="private.mp4",
            storage_path="aa/private",mime_type="video/mp4",size=1,checksum="p",extension="mp4")
        resp = self.client.post(reverse("reels:studio"), {"mode":"file","source":source.uuid,"destination":"shared"})
        self.assertContains(resp,"outside Shared Reels",status_code=400)

    def test_member_can_create_private_reel_from_team_recording(self):
        shared, _ = self.make()
        source = File.objects.create(
            owner=shared.destination.owner, folder=shared.destination, stored_name="test-team-source",
            storage_path="aa/team", display_name="Recording.mp4", mime_type="video/mp4",
            size=1, checksum="team_digest", extension="mp4",
        )
        self.client.force_login(self.editor)
        response = self.client.post(reverse("reels:studio"), {"mode":"file", "source":source.uuid, "destination":"personal"})
        self.assertEqual(response.status_code, 302)
        job = ReelJob.objects.get(creator=self.editor, source=source)
        job.destination = default_destination(self.editor, source, job.title, workspace=job.workspace)
        job.save()
        require_access(job)
        self.assertEqual(job.destination.owner, self.editor)
        self.client.force_login(self.creator)
        self.assertEqual(self.client.get(reverse("reels:detail", args=[job.uuid])).status_code, 404)

    def test_topic_discovery_from_private_project_keeps_workspace(self):
        private, _ = self.make("personal")
        url = reverse("reels:topic_start")
        self.assertContains(self.client.get(url, {"batch": private.uuid}), 'value="personal" selected')
        self.assertEqual(self.client.post(url, {"batch": private.uuid}).status_code, 302)
        self.assertEqual(ReelJob.objects.get(workflow="topic_scan").workspace, "personal")
