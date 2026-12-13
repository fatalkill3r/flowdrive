from .test_support import studio_user
from django.test import TestCase
from django.urls import reverse

from apps.files.models import File, Folder
from apps.sharing.models import SharePermission
from .effects import timeline
from .models import ReelJob
from .transcripts import document, publish


class SpokenSearchTests(TestCase):
    def setUp(self):
        self.owner = studio_user("speaker")
        self.viewer = studio_user("listener")
        self.folder = Folder.objects.create(owner=self.owner, name="Speech")
        self.file = File.objects.create(
            owner=self.owner,
            folder=self.folder,
            extension="mp4",
            display_name="talk.mp4",
            checksum="1234",
            size=30,
            stored_name="123",
            storage_path="aa/123",
        )
        self.doc = document(self.file)
        self.data = dict(
            duration=50,
            segments=[],
            provenance="test",
            phrases=[
                [0, 3, "श्री की दीक्षा। जल"],
                [3, 6, "संरक्षण और कर्म।"],
                [15, 19, "जल संरक्षण water conservation."],
                [22, 24, "Sharing water conservation."],
            ],
        )
        publish(self.doc, self.data)
        self.client.force_login(self.owner)

    def search(self, q):
        return self.client.get(reverse("reels:spoken"), {"q": q})

    def test_hindi_english_boundary_duplicate_and_revision(self):
        publish(self.doc, self.data)
        self.assertEqual(document(self.file), self.doc)
        for q, count in [("दीक्षा", 1), ("श्री", 1), ("कर्म", 1), ("water conservation", 2), ("जल संरक्षण", 2)]:
            self.assertEqual(self.search(q).context["page"].paginator.count, count)
        group = list(self.search("जल संरक्षण").context["groups"])[0]
        url = reverse("reels:spoken_clip", args=[self.doc.pk])
        keys = [r["key"] for r in group["rows"]]
        for _ in range(2):
            self.assertEqual(self.client.post(url, {"passage": keys, "submission": group["submission"]}).status_code, 302)
        job = ReelJob.objects.get()
        clip = job.clips.get()
        self.assertEqual(clip.title,"talk")
        self.assertEqual(clip.kept, [[0, 6000], [15000, 19000]])
        job.state = ReelJob.State.REVIEW
        job.save()
        edit = f"{job.uuid}/0/1"
        another = list(self.search("Sharing").context["groups"])[0]["rows"][0]["key"]
        self.client.post(url, {"draft": edit, "passage": [another]})
        self.client.post(url, {"draft": edit, "passage": keys})
        job.refresh_from_db()
        clip.refresh_from_db()
        self.assertEqual(job.revision, 1)
        self.assertEqual(clip.kept[-1], [22000, 24000])

    def test_search_revoke_trash_version_and_create_permission(self):
        grant = SharePermission.objects.create(
            shared_by=self.owner, shared_with=self.viewer, folder=self.folder, permission="viewer"
        )
        self.client.force_login(self.viewer)
        group = list(self.search("water").context["groups"])[0]
        self.assertFalse(group["editable"])
        key = group["rows"][0]["key"]
        self.assertEqual(
            self.client.post(
                reverse("reels:spoken_clip", args=[self.doc.pk]), {"passage": key}
            ).status_code,
            403,
        )
        grant.delete()
        self.assertEqual(self.search("water").context["page"].paginator.count, 0)
        self.assertEqual(
            self.client.get(
                reverse("reels:spoken_play", args=[self.doc.pk]), HTTP_RANGE="bytes=0-1"
            ).status_code,
            404,
        )
        self.client.force_login(self.owner)
        self.file.is_deleted = True
        self.file.save()
        self.assertEqual(self.search("water").context["page"].paginator.count, 0)
        self.file.is_deleted = False
        self.file.checksum = "5678"
        self.file.save()
        self.assertEqual(self.search("water").context["page"].paginator.count, 0)

    def test_only_the_owner_sees_private_import(self):
        job = ReelJob.objects.create(
            creator=self.owner, youtube_id="abcdefghijk", media_digest="abc", title="Private"
        )
        private = document(job=job)
        publish(private, self.data)
        self.assertEqual(self.search("श्री").context["page"].paginator.count, 2)
        self.client.force_login(self.viewer)
        self.assertEqual(self.search("श्री").context["page"].paginator.count, 0)

    def test_shared_youtube_passages_can_be_used_by_second_editor(self):
        job = ReelJob.objects.create(creator=self.owner, youtube_id="abcdefghijk", media_digest="abc",
                                     workspace="shared", auto_folder=True, title="Shared talk")
        doc = document(job=job)
        publish(doc, self.data)
        self.client.force_login(self.viewer)
        group, = list(self.search("श्री").context["groups"])
        self.assertTrue(group["editable"])
        url = reverse("reels:spoken_clip", args=[doc.pk])
        response = self.client.post(url, {"passage":group["rows"][0]["key"], "workspace":"personal"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ReelJob.objects.filter(creator=self.viewer, youtube_id=doc.youtube_id, workspace="personal").exists())

    def test_small_and_touching_passages_and_duration(self):
        self.assertEqual(timeline([[0, 1000], [2000, 3000]], {"join": 300}), ([30, 30], [9]))
        self.assertEqual(timeline([[0, 500], [500, 1000], [1500, 1540]], {"join": 1000})[1], [0, 0])
        counts, joins = timeline([[0, 600], [700, 800], [1500, 1800]], {"join": 1000})
        self.assertGreaterEqual(sum(counts) - sum(joins), 30)
