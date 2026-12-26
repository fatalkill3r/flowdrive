from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from . import hindi_speech as hi
from . import pipeline
from .youtube_language import caption_language, caption_segments


def timed(text, start=0.2, end=5.5, confidence=-0.2):
    return SimpleNamespace(
        start=start, end=end, text=text, words=[], avg_logprob=confidence, tokens=[1]
    )


class HindiSpeechTests(TestCase):
    def test_actual_loops_instead_of_compressed_hindi(self):
        good = "तो उत्तर गुणों की चर्चा करना बेकार है। मूल माने जो जड़ होती है, जिसके बिना अन्य गुण नहीं होते हैं।"
        self.assertFalse(hi.issues(good))
        self.assertFalse(hi.issues("जैनं जयतु शासनम्। जैनं जयतु शासनम्। यह video हिन्दी में है।"))
        self.assertIn("repeated phrase", hi.issues("बात को समझो " * 10))
        self.assertIn("repeated phrase", hi.issues("नहीं " * 22))
        self.assertIn("repeated phrase", hi.issues("शाप्षा" * 22))
        for damaged in ("हिंस�ा", "स्やथूल", "हिंса", "बात 내", "कथ\udc80"):
            with self.assertRaises(hi.UnclearSpeech):
                hi.validate([[0, 3, damaged]])

    def test_fixed_temperature_no_cross_window_prompt(self):
        model = Mock()
        model.transcribe.return_value = ([timed("श्रावक के मूल गुण।")], None)
        rows, flags = hi.decode(model, [0] * 96000, 23.5, 2)
        self.assertEqual(rows, [[23.7, 29, "श्रावक के मूल गुण।"]])
        self.assertFalse(flags)
        options = model.transcribe.call_args.kwargs
        self.assertEqual(options["language"], "hi")
        self.assertEqual(options["task"], "transcribe")
        self.assertEqual(options["temperature"], 0)
        self.assertIsNone(options["compression_ratio_threshold"])
        self.assertFalse(options["condition_on_previous_text"])
        self.assertTrue(options["word_timestamps"])

    def test_unclear_windows_do_not_pass(self):
        for seg in (
            timed("गलत संकेत", confidence=-1.0),
            timed("अधूरा", end=0.2),
            timed("गलत �"),
        ):
            model = Mock()
            model.transcribe.return_value = ([seg], None)
            self.assertTrue(hi.decode(model, [0] * 96000, 1, 2)[1])

    def test_phrase_splitting_preserves_all_words(self):
        words = [" जैन", " धर्म।", " जियो", " और", " जीने", " दो।"]
        segment = timed("".join(words), 0, 6)
        segment.words = [
            SimpleNamespace(start=n, end=n + 1, word=w) for n, w in enumerate(words)
        ]
        self.assertEqual(
            hi.phrases(segment), [(0, 2, "जैन धर्म।"), (2, 6, "जियो और जीने दो।")]
        )
        segment.words.pop()
        self.assertEqual(hi.phrases(segment), [(0, 6, segment.text.strip())])

    def test_real_hindi_captions_first_and_cached_text_unchanged(self):
        track = {
            "events": [
                {"tStartMs": 100, "dDurationMs": 1000, "segs": [{"utf8": "जीव हिंसा"}]}
            ]
        }
        with (
            TemporaryDirectory() as tmp,
            patch.object(pipeline, "local_transcript") as local,
        ):
            root = Path(tmp)
            pipeline.save(root / "captions.json3", track)
            expected = [[0.1, 1.1, "जीव हिंसा"]]
            self.assertEqual(pipeline.transcript(root, None, "hi"), expected)
            (root / "captions.json3").unlink()
            self.assertEqual(pipeline.transcript(root, None, "hi"), expected)
            local.assert_not_called()

    def test_unusable_track_is_discarded_for_both_phrases_and_text(self):
        track = {
            "events": [
                {"tStartMs": 100, "dDurationMs": 1000, "segs": [{"utf8": "गलत �"}]}
            ]
        }
        self.assertEqual(caption_segments(track, 3600), [])
        bad_piece = {"utf8": "गलत समय", "tOffsetMs": "missing"}
        self.assertEqual(
            caption_segments({"events": [{"tStartMs": 0, "segs": [bad_piece]}]}), []
        )
        self.assertEqual(
            caption_segments({"events": [{"segs": [{"utf8": "no time"}]}]}), []
        )
        with (
            TemporaryDirectory() as tmp,
            patch.object(pipeline, "local_transcript", return_value=[[0, 1, "सही"]]),
        ):
            root = Path(tmp)
            pipeline.save(root / "captions.json3", track)
            self.assertEqual(pipeline.transcript(root, None, "hi"), [[0, 1, "सही"]])
            self.assertFalse((root / "captions.json3").exists())

    def test_original_track_hint_does_not_override_known_language(self):
        info = {"automatic_captions": {"en-orig": [], "hi-orig": []}}
        self.assertEqual(caption_language(info, "hi"), "hi")
        self.assertEqual(caption_language(info, "auto"), "")
        info["formats"] = [
            {"acodec": "aac", "language": "en", "language_preference": 10}
        ]
        self.assertEqual(caption_language(info, "hi"), "en")
        self.assertEqual(caption_language({"automatic_captions": {"hi": []}}, "hi"), "")

    @skipUnless(
        find_spec("numpy") and find_spec("faster_whisper"),
        "Requires the Studio media environment",
    )
    def test_windows_contiguous_and_retry_scoped(self):
        import numpy as np

        audio = np.ones(60 * hi.RATE, dtype=np.float32)
        blocks = list(hi.windows(audio))
        self.assertEqual(blocks[0][0], 0)
        self.assertEqual(blocks[-1][1], len(audio))
        self.assertEqual([a[1] for a in blocks[:-1]], [a[0] for a in blocks[1:]])
        self.assertTrue(all(b - a <= 27 * hi.RATE for a, b in blocks))
        model = Mock()
        model.transcribe.side_effect = [
            ([timed(s)], None) for s in ["अध्ययन", "प�न", "पठन", "चर्चा"]
        ]
        with patch(
            "faster_whisper.vad.get_speech_timestamps",
            return_value=[{"start": 1, "end": hi.RATE}],
        ):
            self.assertEqual(
                [s[2] for s in hi.recognize(model, audio, workers=1)],
                ["अध्ययन", "पठन", "चर्चा"],
            )
        self.assertEqual(
            [call.kwargs["beam_size"] for call in model.transcribe.call_args_list],
            [2, 2, 4, 2],
        )
        model.transcribe.side_effect = None
        model.transcribe.return_value = ([timed("प�न")], None)
        with (
            patch(
                "faster_whisper.vad.get_speech_timestamps",
                return_value=[{"start": 1, "end": hi.RATE}],
            ),
            self.assertRaises(hi.UnclearSpeech),
        ):
            hi.recognize(model, audio[: 6 * hi.RATE], workers=1)

    def test_reject_reversed_overlapping_and_past_end(self):
        for rows in (
            [[1, 0, "उलटा"]],
            [[0, 3, "वाक्य"], [2, 4, "भाग"]],
            [[1, 5, "समय"]],
        ):
            with self.assertRaises(hi.UnclearSpeech):
                hi.validate(rows, duration=4)

    @skipUnless(find_spec("numpy") and find_spec("faster_whisper"), "Requires media environment")
    def test_selection_excludes_bad_windows_without_moving_later_timings(self):
        import numpy as np

        audio = np.ones(60 * hi.RATE, dtype=np.float32)
        spans = list(hi.windows(audio))
        model = Mock()
        model.transcribe.side_effect = [
            ([timed(s)], None) for s in ["अध्ययन", "नहीं " * 22, "चर्चा"]
        ]
        gaps = []
        with patch("faster_whisper.vad.get_speech_timestamps",
                   return_value=[{"start": 1, "end": hi.RATE}]):
            rows = hi.recognize(model, audio, workers=1, gaps=gaps)
        self.assertEqual([r[2] for r in rows], ["अध्ययन", "चर्चा"])
        self.assertEqual(gaps, [[v / hi.RATE for v in spans[1]]])
        self.assertAlmostEqual(rows[-1][0], spans[-1][0] / hi.RATE + .2)
        model.reset_mock()
        model.transcribe.side_effect = [([timed("पठन")], None)]
        with patch("faster_whisper.vad.get_speech_timestamps",
                   return_value=[{"start": 1, "end": hi.RATE}]):
            repaired = hi.recognize(model, audio, workers=1, verified=rows)
        self.assertEqual([r[2] for r in repaired], ["अध्ययन", "पठन", "चर्चा"])
        model.transcribe.assert_called_once()
        self.assertEqual(repaired[0], rows[0])
        self.assertEqual(repaired[2], rows[1])

    def test_partial_selection_is_separate_from_search_and_bound_to_media(self):
        self.assertEqual(list(pipeline.discovery_windows(
            [[0, 5, "पहला"], [30, 40, "दूसरा"]], [(5, 30)])), [[0], [1]])
        meta = {"duration": 120, "digest": "recording-a"}
        rows = [[30, 37, "अध्ययन"]]

        def partial(*args, gaps):
            gaps.append([0, 23])
            return rows

        with TemporaryDirectory() as tmp, patch.object(pipeline, "local_transcript", side_effect=partial) as local:
            work = Path(tmp)
            for _ in range(2):
                self.assertEqual(pipeline.selection_speech(work, None, "hi", meta), (rows, [[0, 23]]))
            self.assertFalse((work / "transcript.json").exists())
            local.assert_called_once()
            pipeline.selection_speech(work, None, "hi", dict(meta, digest="recording-b"))
            self.assertEqual(local.call_count, 2)
            pipeline.save(work / "transcript.json", [[0, 6, "आरम्भ"], *rows])
            segments, gaps = pipeline.selection_speech(work, None, "hi", meta)
            self.assertFalse(gaps)
            self.assertEqual(segments[0][2], "आरम्भ")

    def test_missing_speech_checks_the_audio_at_the_correct_offset(self):
        voice = [{"start": hi.RATE, "end": 9 * hi.RATE}]
        self.assertTrue(hi.missing_speech([[101, 109, "की ल"]], voice, 100, 20))
        self.assertTrue(hi.missing_speech([[101, 104, "पहला भाग"]], voice, 100, 20))
        self.assertTrue(hi.missing_speech([[106, 109, "दूसरा भाग"]], voice, 100, 20))
        self.assertFalse(
            hi.missing_speech([[101, 109, "श्रावक के ये आठ मूल गुण हैं।"]], voice, 100, 20)
        )
        self.assertFalse(hi.missing_speech([[101, 109, "की ल"]], [], 100, 20))
