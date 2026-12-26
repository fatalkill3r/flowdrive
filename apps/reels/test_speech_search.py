from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from apps.files.models import Folder
from . import topics
from .models import ReelJob
from .pipeline import words
from .speech_search import find_hits
from .test_support import studio_user
from .transcripts import document, publish


class SearchTests(TestCase):
    def setUp(self):
        self.user = studio_user("reader")
        self.client.force_login(self.user)
        self.job = ReelJob.objects.create(
            creator=self.user, youtube_id="abcdefghijk", media_digest="abc", title="Talk",
            duration=600, state=ReelJob.State.REVIEW,
            destination=Folder.objects.create(owner=self.user, name="Reels"),
        )
        self.doc = document(job=self.job)
        self.editor = reverse("reels:transcript_page", args=[self.job.uuid])
        self.spoken = reverse("reels:spoken")

    def index(self, *lines):
        phrases = [[i*3, i*3 + 3, text] for i, text in enumerate(lines)]
        publish(self.doc, dict(phrases=phrases, duration=600, segments=phrases, provenance="fixture"))

    def search(self, query, exact=False, layout="matches"):
        return self.client.get(self.editor, {"layout": layout, "q": query, "exact": int(exact)}).json()

    def test_hinglish_mixed_script_and_literal_in_each_view(self):
        self.index("ज्ञान का दान।", "ज्ञान का दान, ज्ञान का दान", "GYAN ka daan", "दान का ज्ञान")
        for layout in ["matches", "paragraphs", "timed"]:
            result = self.search("Gyaan का daan", layout=layout)
            self.assertEqual(result["matches"], [[0, 0, 3, "smart"], [1, 0, 3, "smart"], [1, 3, 3, "smart"],
                                                 [2, 0, 3, "smart"]])
            if layout == "matches":
                self.assertNotIn("rows", result)
            else:
                self.assertEqual(result["rows"][0]["text"], "ज्ञान का दान।")
            self.assertEqual(self.search("gyan ka daan", layout=layout)["matches"][0], [2, 0, 3, "exact"])
            self.assertEqual(self.search("gyan ka daan", True, layout)["matches"], [[2, 0, 3, "exact"]])

    def test_variants_and_compounds_preserve_source_lengths(self):
        self.index("सदाचार, सदाचार। कभूतर साइकल टेंशन फ्री", "सम्यक दर्शन सम्यग्दर्शन",
                   "मोक्षमार्ग प्रकाशक और पुरुषार्थ सिद्धि उपाय", "आत्मा का स्वभाव, ज्ञान का महत्त्व",
                   "कषाय स्वाध्याय तत्वार्थसूत्र शान्ति", "भगवान महावीर का जीवन")
        for query, count in [
            ("sadachar", 2), ("sadaachaar", 2), ("कबूतर", 1), ("साइकिल", 1), ("tension free", 1),
            ("tension फ्री", 1), ("samyak darshan", 2), ("सामान्य", 0), ("moksh marg prakashak", 1),
            ("purusharth siddhi upay", 1), ("aatma ka swabhav", 1), ("ज्ञान ka mahatva", 1),
            ("kashay", 1), ("swadhyay", 1), ("tattvarth sutra", 1), ("शांति", 1), ("bhagwan mahaveer", 1),
        ]:
            with self.subTest(query=query):
                self.assertEqual(len(self.search(query)["matches"]), count)
        self.assertEqual(self.search("samyak darshan")["matches"], [[1, 0, 2, "smart"], [1, 2, 1, "smart"]])
        self.assertEqual(self.search("सम्यग्दर्शन", True)["matches"], [[1, 2, 1, "exact"]])
        self.assertEqual(self.search("कबूतर", True)["matches"], [])

    def test_upvas_spellings_preserve_hindi_and_exact_search(self):
        self.index("तीन उपवास किए।")
        for q in ("upvas", "upvaas", "upwas", "upavaas"):
            self.assertEqual(self.search(q)["matches"], [[0, 1, 1, "smart"]])
            self.assertEqual(self.search(q, True)["matches"], [])
        self.assertEqual(self.search("उपवास", True)["matches"], [[0, 1, 1, "exact"]])

    def test_repeated_overlapping_and_cross_caption_ranges(self):
        self.index("एक ताकत ताकत", "ताकत", "ज्ञान", "का", "दान")
        self.assertEqual(self.search("ताकत ताकत")["matches"], [[0, 1, 2, "exact"], [0, 2, 2, "exact"]])
        self.assertEqual(self.search("gyan का daan")["matches"], [[2, 0, 3, "smart"]])
        response = self.client.get(self.spoken, {"q": "ताकत"})
        self.assertEqual(response.context["match_count"], 3)
        self.assertEqual(response.context["page"].paginator.count, 2)
        self.assertContains(response, "<mark>ताकत</mark>", count=3)
        group, = self.client.get(self.spoken, {"q": "gyan ka daan"}).context["groups"]
        self.assertEqual(group["rows"][0]["end"], "0:15")
        self.assertEqual(group["rows"][0]["label"], "0:06")

    def test_approximate_fallback_is_labelled_and_separate(self):
        self.index("सदाचार ज्ञान। पूजा की।", "pool full", "काल")
        self.assertEqual(self.search("sadachr")["matches"], [[0, 0, 1, "similar"]])
        self.assertEqual(self.search("sadachr", True)["matches"], [])
        self.assertEqual(self.search("पूजा")["related"], "पूजन")
        self.assertIsNone(self.search("पूजा", True)["related"])
        for wrong in ["कि", "कल", "pul", "ज्ञा", "ज्ञानदान"]:
            self.assertEqual(self.search(wrong)["matches"], [])
        self.index("सदाचार", "sadachr")
        self.assertEqual(self.search("sadachr")["matches"], [[1, 0, 1, "exact"]])

    def test_fresh_and_rebuilt_index_mutation(self):
        self.index("स्वाध्याय नमस्कार")
        self.index("अहिंसा")
        self.assertFalse(find_hits(self.doc.passages.all(), words("swadhyay")))
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM reels_spoken_sounds")
        call_command("rebuild_spoken_search", stdout=StringIO())
        call_command("rebuild_spoken_search", stdout=StringIO())
        self.assertEqual(len(self.search("ahimsa")["matches"]), 1)
        self.doc.delete()
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM reels_spoken_sounds")
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_boundaries_limits_and_escaping(self):
        self.index("<script>alert(1)</script> सदाचार", *["शब्द"]*24)
        self.assertEqual(len(self.search("शब्द " * 24)["matches"]), 1)
        self.assertTrue(self.search("शब्द " * 25)["too_long"])
        self.assertEqual(self.search('"(*)" OR NEAR')["matches"], [])
        self.assertEqual(self.search('***')["matches"], [])
        r = self.client.get(self.spoken, {"q": "sadachar"})
        self.assertContains(r, "&lt;script&gt;alert(1)&lt;/script&gt; <mark>सदाचार</mark>")
        self.assertEqual(self.client.get(self.spoken, {"q": "sadachar", "exact": "1"}).context["match_count"], 0)

    def test_topic_preview_uses_matching_words_and_respects_scope(self):
        self.index("स्वभाव", "ज्ञान", "का", "दान", "सदाचार")
        for scope, count in [([0, 18000], 1), ([0, 9000], 0), ([6000, 15000], 0)]:
            scores, evidence = topics.anchors(self.doc, scope, ["gyan ka daan"])
            picks = topics.preview_matches(self.doc, scores, evidence, 30000, scope)
            self.assertEqual(len(picks), count)
            if count:
                self.assertEqual(picks[0], dict(text="ज्ञान का दान", start=3000, end=12000))
        self.assertFalse(topics.anchors(self.doc, [0, 15000], ["sadachr"])[0])

    @patch("apps.reels.topics.ask", side_effect=AssertionError("Unexpected model call"))
    def test_private_hits_and_spelling_suggestions_do_not_leak(self, model):
        self.index("सदाचार ग्यान")
        self.client.force_login(studio_user("other"))
        for q in ("ज्ञान", "gyan", "sadachar", "sadachr"):
            self.assertEqual(self.client.get(self.editor, {"q": q, "layout": "matches"}).status_code, 404)
            r = self.client.get(self.spoken, {"q": q})
            self.assertEqual(r.context["match_count"], 0)
            self.assertNotContains(r, "सदाचार")
        model.assert_not_called()
