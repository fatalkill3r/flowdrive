import tempfile
import uuid
from pathlib import Path
from unittest import TestCase as UnitTest
from unittest.mock import patch

from .test_support import studio_user
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.files.models import Folder

from . import topic_discovery as discovery
from .editing import editor_row, read_edit
from .effects import finished_frames, new_effects
from .jobs import prepare_topic_list
from .models import ChannelUpload, ReelJob, ReelTopic
from .transcripts import document, private_media, publish


class DiscoveryCoverageTests(UnitTest):
    def test_window_split_and_distant_joins_use_all_the_evidence(self):
        phrases = [
            (i * 400, i * 400 + 34, f"A specific teaching from passage {i}")
            for i in range(3)
        ]
        seen = []

        def query(prompt, schema):
            fields = schema["properties"]
            if "ideas" in fields:
                ids = fields["ideas"]["items"]["properties"]["first"]["enum"]
                seen.extend(ids)
                return {
                    "ideas": [
                        {"first": i, "last": i, "idea": f"Evidence {i}"} for i in ids
                    ]
                }
            if "groups" in fields:
                return {"groups": [[0, 1, 2]]}
            if "part1" in fields:
                return {key: 0 for key in fields}
            self.assertIn("0–0 + 1–1 + 2–2", prompt)
            return {
                "choice": 0,
                "title": "A specific teaching",
                "takeaway": "How the parts fit",
                "quotes": [p[2] for p in phrases],
            }

        with patch.object(discovery, "ask", side_effect=query):
            topics = discovery.discover_topics(phrases, "en", lambda _: None)
        self.assertEqual(set(seen), {0, 1, 2})
        self.assertEqual(
            topics[0]["ranges"], [[0, 34000], [400000, 434000], [800000, 834000]]
        )
        self.assertEqual(finished_frames(topics[0]["ranges"], new_effects()), 3060)

    def test_shared_detail_does_not_merge_unrelated_teachings_transitively(self):
        evidence = [(i, i, str(i)) for i in range(5)]
        groups = discovery.group_ideas(
            evidence, lambda _: None, lambda *_: {"groups": [[0, 1, 2], [2, 3, 4]]}
        )
        self.assertCountEqual([e for group in groups for e in group], evidence)
        self.assertFalse(
            any(evidence[0] in group and evidence[4] in group for group in groups)
        )

    def test_dense_windows_split_after_model_limit_without_losing_last_phrase(self):
        phrases = [(i * 5, i * 5 + 4, "speech") for i in range(10)]

        def query(prompt, schema):
            ids = schema["properties"]["ideas"]["items"]["properties"]["first"]["enum"]
            if len(ids) > 5:
                raise ValueError("incomplete")
            return {"ideas": [{"first": ids[0], "last": ids[-1], "idea": "an idea"}]}

        self.assertEqual(
            [(a, b) for a, b, _ in discovery.identify(phrases, lambda _: None, query)],
            [(0, 4), (5, 9)],
        )

    def test_short_empty_and_unsupported_passages(self):
        self.assertEqual(discovery.discover_topics([], "en", self.fail), [])
        self.assertEqual(
            discovery.discover_topics([(0, 88, "short")], "en", self.fail), []
        )
        result = discovery.select_topic(
            [(1, 99, "an exact quote")],
            [(0, 0, "idea")],
            "English",
            lambda *_: {
                "choice": 0,
                "title": "Idea",
                "takeaway": "Idea",
                "part1": -1,
            },
        )
        self.assertIsNone(result)

    def test_source_duration_in_band_can_still_be_too_short_after_join(self):
        phrases = [(0, 45, "first"), (500, 545, "second")]
        self.assertFalse(
            discovery.cut_options(phrases, [(0, 0, "first"), (1, 1, "second")])
        )

    def test_proof_must_be_available_in_each_part_and_support_the_headline(self):
        parts = ["पहले अपने भाव को देखो।", "फिर अपने भाव की दिशा देखो।"]

        def check(title, votes):
            return discovery.quoted_topic(title, "एक विचार", parts, lambda *_: votes)

        self.assertEqual(
            check("अपने भाव को देखो", {"part1": 0, "part2": 0}),
            ("अपने भाव को देखो", parts[0]),
        )
        self.assertIsNone(check("अपने भाव को देखो", {"part1": 0, "part2": -1}))
        self.assertIsNone(check("अपने भाव को देखो", {"part1": 5, "part2": 0}))
        self.assertIsNone(check("आर्टिफिशियल इंटेलिजेंस का विकास", {}))


class TopicSelectionTests(TestCase):
    def setUp(self):
        self.owner = studio_user("topic-owner")
        self.client.force_login(self.owner)
        self.folder = Folder.objects.create(owner=self.owner, name="Reels")
        self.scan = ReelJob.objects.create(
            creator=self.owner,
            workflow="topic_scan",
            youtube_id="x" * 11,
            language="hi",
            media_digest="v1",
            duration=710,
            title="A lecture",
            state="topics",
            auto_folder=True,
        )
        self.topics = [
            ReelTopic.objects.create(
                scan=self.scan,
                title=f"Topic {i}",
                takeaway="A teaching",
                excerpt="Evidence",
                ranges=[[10000, 54000], [600000, 660000]],
            )
            for i in range(2)
        ]
        self.url = reverse("reels:topic_list", args=[self.scan.uuid])

    def test_review_and_generate_only_the_selected_topics_idempotently(self):
        t, other = self.topics
        self.assertContains(self.client.get(self.url), "2 passages combined")
        pick = reverse("reels:topic_select", args=[self.scan.uuid, t.pk])
        self.assertTrue(self.client.post(pick, {"selected": "yes"}).json()["selected"])
        self.assertContains(
            self.client.post(self.url, {"action": "review", "topic": [t.pk]}),
            "Generate 1 reel",
        )
        data = {
            "action": "generate",
            "topic": [t.pk],
            "submission": str(uuid.uuid4()),
            "template": "plain",
            "destination": str(self.folder.uuid),
        }
        r = self.client.post(self.url, data)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.post(self.url, data).url, r.url)
        t.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(other.batch_id)
        self.assertFalse(t.selected)
        job = t.batch
        self.assertEqual(
            (job.workflow, job.language, job.state, job.media_digest),
            ("topic_reels", "hi", "queued", "v1"),
        )
        self.assertIsNone(job.draft_at)
        clip = job.clips.get()
        self.assertEqual(clip.kept, t.ranges)
        self.assertFalse(ChannelUpload.objects.exists())
        data["submission"] = str(uuid.uuid4())
        self.assertEqual(self.client.post(self.url, data).status_code, 400)
        self.assertContains(self.client.get(self.url), "View reel batch")

    def test_discovery_selection_has_no_legacy_ten_reel_cap(self):
        for i in range(10):
            self.scan.discovered_topics.create(
                title=f"Teaching {i}",
                takeaway="Teaching",
                excerpt="Source",
                ranges=[[0, 91000]],
            )
        ids = list(self.scan.discovered_topics.values_list("pk", flat=True))
        response = self.client.post(
            self.url,
            {
                "action": "edit",
                "topic": ids,
                "submission": str(uuid.uuid4()),
                "template": "plain",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ReelJob.objects.get(workflow="topic_reels").clips.count(), 12)

    def test_edit_bounds_and_cross_owner_access(self):
        t = self.topics[0]
        data = {
            "action": "edit",
            "topic": [t.pk],
            "submission": str(uuid.uuid4()),
            "template": "plain",
        }
        self.client.post(self.url, data)
        t.refresh_from_db()
        self.assertIsNotNone(t.batch.draft_at)
        c = t.batch.clips.get()
        row = editor_row(c)
        row["ranges"] = [[0, 45000], [90000, 135000]]
        with self.assertRaisesRegex(ValueError, "90–120"):
            read_edit(c, row, 710000, True)
        read_edit(c, row, 710000, False)
        row["ranges"] = [[0, 60000], [90000, 150300]]
        with self.assertRaisesRegex(ValueError, "90–120"):
            read_edit(c,row,710000,True)
        row["ranges"][-1][1] -= 600
        read_edit(c, row, 710000, True)
        self.assertEqual(c.finished_runtime, 120)
        self.client.force_login(studio_user("other-owner"))
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, data).status_code, 404)
        self.assertEqual(
            self.client.post(
                reverse("reels:topic_select", args=[self.scan.uuid, t.pk]),
                {"selected": "yes"},
            ).status_code,
            404,
        )

    def test_old_url_and_existing_batch_reopen_same_scanned_version(self):
        start = reverse("reels:topic_start")
        self.assertEqual(
            self.client.post(start, {"url": "https://youtu.be/" + "x" * 11}).url,
            reverse("reels:detail", args=[self.scan.uuid]),
        )
        self.assertEqual(
            self.client.post(start, {"batch": self.scan.uuid}).url,
            reverse("reels:detail", args=[self.scan.uuid]),
        )
        self.assertEqual(ReelJob.objects.filter(workflow="topic_scan").count(), 1)
        self.assertEqual(
            self.client.post(start, {"url": "https://example.org"}).status_code, 400
        )

    def test_url_only_scan_publishes_a_manual_list_and_preserves_media(self):
        response = self.client.post(
            reverse("reels:topic_start"), {"url": "https://youtu.be/newvideo_01"}
        )
        self.assertEqual(response.status_code, 302)
        scan = ReelJob.objects.get(youtube_id="newvideo_01", workflow="topic_scan")
        self.assertEqual((scan.state, scan.language), ("queued", "auto"))
        scan.state = "preparing"
        scan.save()
        with (
            tempfile.TemporaryDirectory() as tmp,
            override_settings(REEL_WORK_ROOT=Path(tmp) / "reels"),
        ):
            work = Path(tmp) / str(scan.uuid)
            (work / "sources").mkdir(parents=True)
            (work / "sources/video.mp4").write_bytes(b"fixture")
            scan.media_digest = "hash"
            doc = document(job=scan, language="hi")
            publish(
                doc,
                {
                    "duration": 120,
                    "segments": [[0, 120, "विचार"]],
                    "phrases": [[0, 120, "विचार"]],
                    "provenance": "fixture",
                },
            )
            result = [
                {
                    "title": "विचार",
                    "takeaway": "विचार",
                    "excerpt": "विचार",
                    "ranges": [[0, 95000]],
                }
            ]
            with patch.object(
                discovery, "discover_topics", return_value=result
            ) as find:
                prepare_topic_list(
                    scan,
                    work,
                    {
                        "title": "Talk",
                        "digest": "hash",
                        "duration": 120,
                        "channel_id": "UCj_kXcjqYyQepzonmM2Zc_g",
                    },
                )
                self.assertEqual(find.call_args.args[:2], ([(0, 120, "विचार")], "hi"))
            scan.refresh_from_db()
            self.assertEqual((scan.state, scan.language), ("topics", "hi"))
            self.assertTrue(private_media(doc).exists())
            self.assertFalse(work.exists())
            self.assertEqual(scan.discovered_topics.get().ranges, [[0, 95000]])
            self.assertFalse(scan.clips.exists() or ChannelUpload.objects.exists())
