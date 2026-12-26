import json
from unittest import TestCase
from unittest.mock import patch

from . import pipeline


class DiscoveryTests(TestCase):
    def setUp(self):
        self.phrases = [(i * 10, i * 10 + 9, f"Phrase {i} " + "speech " * 24) for i in range(120)]

    def test_windows_cover_all_eligible_words_and_overlap(self):
        windows = list(pipeline.discovery_windows(self.phrases, [(510, 540)]))
        self.assertEqual(set().union(*windows), set(range(120)) - {51, 52, 53})
        self.assertTrue(set(windows[0]) & set(windows[1]))
        self.assertTrue(all(max(w) < 51 or min(w) > 53 for w in windows))

    def test_full_text_discovery_and_global_comparison_can_choose_the_last_section(self):
        seen = set()

        def answer(prompt, schema):
            if "clips" in schema["properties"]:
                ids = schema["properties"]["clips"]["items"]["properties"]["index"]["enum"]
                for i in ids:
                    self.assertIn(f"{i} {self.phrases[i][2]}", prompt)
                seen.update(ids)
                return {"clips": [{"index": ids[-1], "title": "Idea", "takeaway": "Explanation"}]}
            self.assertEqual(seen, set(range(120)))
            self.assertNotIn("user timestamp", prompt)
            rows = json.loads(prompt.split("actual spoken words]:\n")[1])
            return {"order": [row[0] for row in sorted(rows, key=lambda row: -row[1])]}

        with patch.object(pipeline, "ask", side_effect=answer):
            candidates = pipeline.discover(self.phrases, [], "", 3, "English")
            ranked = pipeline.rank_candidates(candidates, self.phrases, "", 3, 0)
        self.assertEqual(ranked[0]["index"], 119)

    def test_long_recording_ranking_is_bounded_and_keeps_distinct_backups(self):
        def repeated_id(prompt, schema):
            choices = schema["properties"]["order"]
            self.assertLessEqual(len(choices["items"]["enum"]), 32)
            self.assertIn("user timestamp of 600s", prompt)
            return {"order": [0] * choices["maxItems"]}

        candidates = [dict(index=i, title="Title", takeaway="Idea") for i in range(100)]
        with patch.object(pipeline, "ask", side_effect=repeated_id):
            ranked = pipeline.rank_candidates(candidates, self.phrases, "", 10, 600)
        self.assertCountEqual([r["index"] for r in ranked], range(100))

    def test_no_model_calls_for_exhausted_followup(self):
        with patch.object(pipeline, "ask") as ask:
            self.assertEqual(pipeline.discover(self.phrases, [(0, 1200)], "", 3, "English"), [])
            ask.assert_not_called()

    def test_hindi_channel_titles_are_grounded_in_the_selected_speech(self):
        excerpt = "मनुष्य गति में कर्मों का क्या प्रभाव होता है?"
        with patch.object(pipeline, "ask", return_value={"title": "मनुष्य गति और कर्म"}) as model:
            self.assertEqual(pipeline.hindi_reel_title("मनुष्य गति और कर्म", excerpt), "मनुष्य गति और कर्म")
            model.assert_not_called()
            self.assertEqual(pipeline.hindi_reel_title("Eine Erklärung", excerpt), "मनुष्य गति और कर्म")
            self.assertIn(excerpt, model.call_args.args[0])
            model.return_value = {"title": "Объяснение"}
            with self.assertRaisesRegex(ValueError, "title could not be verified"):
                pipeline.hindi_reel_title("Eine Erklärung", excerpt)
            model.reset_mock()
            with self.assertRaisesRegex(ValueError, "no Hindi transcript"):
                pipeline.hindi_reel_title("मनुष्य गति", "foreign foreign foreign")
            model.assert_not_called()

    def test_channel_titles_at_the_schema_limit_are_rewritten_before_rendering(self):
        title = "सम्यक दर्शन की प्राप्ति की प्रक्रिया और उसमें विपरीत कारणों से बाधा की"
        self.assertEqual(len(title), 70)
        excerpt = "सम्यक दर्शन की प्राप्ति नहीं भी होती।"
        with patch.object(pipeline, "ask", side_effect=[{"title": "सम्यक दर्शन —"}, {"title": "सम्यक दर्शन की प्राप्ति"}]) as model:
            self.assertEqual(pipeline.hindi_reel_title(title, excerpt), "सम्यक दर्शन की प्राप्ति")
            self.assertEqual(model.call_count, 2)
            self.assertIn(excerpt, model.call_args.args[0])

    def test_damaged_hindi_words_are_rewritten_but_standalone_acronyms_are_valid(self):
        excerpt = "अंतरकरण और उपशम विधान में क्या अंतर है?"
        with patch.object(pipeline, "ask", return_value={"title": excerpt}) as model:
            good = "AI और जीवन में ज्ञान का महत्व"
            self.assertEqual(pipeline.hindi_reel_title(good, excerpt), good)
            model.assert_not_called()
            for damaged in ("आगाल-प्रत्यागyal और कर्म का उदय", "कर्म का उद� कैसे होता है?"):
                self.assertEqual(pipeline.hindi_reel_title(damaged, excerpt), excerpt)
            self.assertEqual(model.call_count, 2)
