from unittest import TestCase
from unittest.mock import patch

from . import extension, pipeline


class ExtensionSelectionTests(TestCase):
    phrases = (
        (0, 5, "Already kept"),
        (6, 24, "First flush diverts dirt before water reaches the tank."),
        (26, 46, "Rainwater harvesting collects runoff from the roof."),
        (48, 51, "Welcome everyone."),
        (90, 100, "Rainwater harvesting collects runoff from the roof."),
        (110, 129, "Inspect the covered tank and clear the gutter."),
        (132, 138, "Use stored water on the garden during dry spells."),
    )

    def options(self, scope, baseline=None):
        return {
            "seeds": [[26000, 46000]],
            "baseline": baseline or [],
            "scope": scope,
            "timing": {"join": 1000},
            "topic": "Rainwater harvesting",
        }

    def test_extension_stops_on_finished_frames_and_preserves_existing_passages(self):
        calls, reports = [], []

        def nominate(phrases, group, *args):
            calls.append(group)
            return [(i, i, "Adds an explanation") for i in group if i in (1, 5, 6)]

        with patch.object(extension, "nominate", side_effect=nominate):
            result = extension.suggest(self.options([0, 140000], [[0, 5000]]), self.phrases, reports.append)
        self.assertEqual([r["start"] for r in result["passages"]], [6000, 110000, 132000])
        self.assertEqual(result["finished_ms"], 64000)  # 68 s of footage, four 1 s joins
        self.assertNotIn(4, set().union(*calls))  # repeated seed
        self.assertTrue(any(r["passages"] for r in reports))

    def test_shortfall_and_overlap_with_seed_never_add_filler(self):
        with patch.object(extension, "nominate", return_value=[]) as ai:
            result = extension.suggest(
                self.options([26000, 46000], [[30000, 40000]]), self.phrases, lambda r: None
            )
        ai.assert_not_called()
        self.assertEqual(result["finished_ms"], 20000)
        self.assertEqual(result["passages"], [])

    def test_verifier_can_only_quote_the_candidate_for_its_reason(self):
        anchor = "हम वर्षा का पानी जमा करते हैं।"
        candidate = "जाली छत की धूल रोकती है। टंकी का ढक्कन बंद रखें।"

        def answer(prompt, schema):
            quotes = schema["properties"]["p0"]["properties"]["quote"]["enum"]
            self.assertNotIn(anchor, quotes)
            self.assertIn("जाली छत की धूल रोकती है।", quotes)
            return {"p0": {"label": "direct", "quote": quotes[1]}}

        with patch.object(pipeline, "ask", side_effect=answer):
            self.assertEqual(
                pipeline.verified_candidates("Jal", [(0, 0, 0)], [[5, 10, candidate]], context=anchor),
                [(0, 0, 0)],
            )

    def test_nearby_context_can_finish_without_distant_review(self):
        rows = [(0, 20, "Seed"), (20, 61, "Local explanation"), (80, 92, "Distant speech")]
        opts = {
            "seeds": [[0, 20000]],
            "baseline": [],
            "scope": [0, 92000],
            "timing": {"join": 1000},
            "topic": "Topic",
        }
        with patch.object(extension, "nominate", return_value=[(1, 1, "Setup")]) as ai:
            result = extension.suggest(opts, rows, lambda r: None)
        self.assertEqual(ai.call_count, 1)
        self.assertEqual(result["finished_ms"], 61000)

    def test_rejects_gaps_and_unverified_candidates(self):
        rows = [(0, 2000, "One"), (9000, 11000, "Two"), (12000, 15000, "Three")]
        choices = [
            {"first": 0, "last": 1, "reason": "Crosses silence"},
            {"first": 0, "last": 2, "reason": "Missing ID"},
            {"first": 2, "last": 2, "reason": "Maybe relevant"},
        ]
        with (
            patch.object(extension, "ask", return_value={"passages": choices}),
            patch.object(extension, "verified_candidates", return_value=[]) as verify,
        ):
            self.assertEqual(extension.nominate(rows, [0, 2], "Topic", "Seed", "Kept", 40), [])
            self.assertEqual(verify.call_args.args[1], [(0, 2, 2)])
            extension.nominate(rows, [0, 1, 2], "Topic", "Seed", "Kept", 40)
            self.assertEqual(verify.call_args.args[1], [(0, 2, 2)])
