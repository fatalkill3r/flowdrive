from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .test_support import studio_user
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.files.models import File, Folder
from apps.sharing.models import ShareLink

from .effects import finished_frames, new_effects
from .endings import close_reel, timed_pauses
from .jobs import directory, review_marked_cuts
from .models import ReelClip, ReelJob


class EndingTests(SimpleTestCase):
    def test_fallback_only_uses_measured_pauses_between_verified_words(self):
        phrases = [[10, 14, "First point."], [14.6, 18, "Answer."], [18.3, 22, "Next."], [45, 49, "Later."]]
        self.assertEqual(timed_pauses(phrases, [9, 12, 14.3, 18.2, 25]),
                         [[9, 14.3, "First point."], [14.3, 18.2, "Answer."]])
        self.assertFalse(timed_pauses(phrases, [9, 12, 17, 25]))

    def test_joins_keep_context_and_only_accept_a_complete_final_point(self):
        rows = [
            (150, 156, "First measure the depth."),
            (156, 162, "A decrease means the well has refilled."),
            (162, 166, "Now consider the other well."),
        ]
        earlier = [
            (0, 40, "Why measure the well?"),
            (100, 150, "We use the same mark every week."),
            *rows,
        ]

        def answer(prompt, schema):
            if "closing_id" in schema["properties"]:
                return {"closing_id": 1}
            if "quote" in schema["properties"]:
                return {"quote": "the well has refilled"}
            self.assertIn("Why measure the well?", prompt)
            self.assertIn("Now consider the other well.", prompt)
            return {
                "sentence_finished": True,
                "teaching_delivered": True,
                "stands_alone": True,
            }

        self.assertEqual(
            close_reel(
                earlier, [[0, 40], [100, 157]], "Water level", rows, 90, 119.7, answer
            ),
            [[0, 40], [100, 162]],
        )

    def test_unanswered_topic_or_truncated_audio_is_held(self):
        rows = [(0, 90, "The reason behind this is"), (90, 93, "because")]
        for flag in ("sentence_finished", "teaching_delivered", "stands_alone"):

            def query(prompt, schema, flag=flag):
                if "closing_id" in schema["properties"]:
                    return {"closing_id": 0}
                return {key: key != flag for key in schema["properties"]}

            self.assertIsNone(
                close_reel(rows, [[0, 91]], "A question", rows, 90, 119, query)
            )
        self.assertIsNone(
            close_reel(rows, [[0, 91]], "A question", [], 90, 119, self.fail)
        )

    def test_explicit_promise_is_not_a_completed_sentence_topic(self):
        rows = [(0, 92, "आइए हम आपको बताएँगे कि इसका क्या कारण है।"), (92, 95, "सबसे पहले")]
        self.assertIsNone(close_reel(rows, [[0, 92]], "कारण", rows, 90, 119, self.fail))

    def test_closing_time_applies_to_new_exports_and_preserves_old_effects(self):
        self.assertEqual(finished_frames([[0, 100000]], new_effects()), 3018)
        self.assertEqual(finished_frames([[0, 100000]], {}), 3000)
        self.assertEqual(
            finished_frames([[0, 100000]], {**new_effects(), "fadeOut": 0}), 3000
        )


class EndingReviewTests(TestCase):
    def setUp(self):
        self.owner = studio_user("speaker")
        self.folder = Folder.objects.create(owner=self.owner, name="Reels")
        self.job = ReelJob.objects.create(
            creator=self.owner,
            destination=self.folder,
            state="rendering",
            title="Review",
            duration=120,
        )
        self.clip = ReelClip.objects.create(
            job=self.job, number=1, title="Answer", start=0, end=90
        )

    def test_manual_export_waits_in_editor_without_publishing_an_unconfirmed_cut(self):
        with TemporaryDirectory() as path, override_settings(REEL_WORK_ROOT=Path(path)):
            directory(self.job).mkdir()
            task = self.job.analyses.create(kind="cutcheck", status="pending")
            self.assertFalse(review_marked_cuts(self.job, [self.clip]))
            self.job.refresh_from_db()
            task.refresh_from_db()
            self.assertEqual((self.job.state, task.status), ("review", "review"))
            self.assertEqual(task.result["1"]["suggested"], [])
            self.assertFalse(ShareLink.objects.exists())

    def test_poster_uses_the_same_share_permissions_as_its_mp4(self):
        file = File.objects.create(
            owner=self.owner,
            folder=self.folder,
            display_name="Answer.mp4",
            size=1000,
            stored_name=str(self.clip.output_key),
            mime_type="video/mp4",
            extension="mp4",
        )
        self.clip.output = file
        self.clip.save()
        link = ShareLink.objects.create(file=file, created_by=self.owner)
        url = reverse("public_sharing:reel_poster", args=[link.token, file.uuid])
        self.assertContains(
            self.client.get(reverse("public_sharing:item", args=[link.token])),
            f'poster="{url}"',
        )
        from django.http import HttpResponse

        with patch(
            "apps.reels.media.reel_poster",
            return_value=HttpResponse(b"jpg", content_type="image/jpeg"),
        ) as cover:
            self.assertEqual(self.client.get(url).status_code, 200)
            link.expires_at = timezone.now()
            link.save()
            self.assertEqual(self.client.get(url).status_code, 404)
            cover.assert_called_once()
