import io
import json
import os
import tempfile
import wave
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from . import pipeline, topic_discovery


class LocalModelTests(TestCase):
    def test_long_replay_with_a_stale_broadcast_clock_needs_all_fragments(self):
        size = 2146
        fragments = [
            {"url": f"https://v.googlevideo.com/videoplayback?sq={i}", "fragment_count": size}
            for i in range(size)
        ]
        formats = [
            dict(fragments=fragments.copy(), vcodec=video, acodec=audio, protocol="http_dash_segments")
            for video, audio in [("avc1", "none"), ("none", "aac")]
        ]
        info = dict(requested_formats=formats, duration=10933, live_status="post_live")

        def probe(url):
            return nullcontext(SimpleNamespace(headers={
                "X-Sequence-Num": url.split("=")[-1], "X-Head-Seqnum": "2145",
                "X-Head-Time-Millis": "10723066",
            }))

        with patch.object(pipeline, "fragment_end", side_effect=[10728.067, 10728.06, 5, 5.016]):
            self.assertEqual(pipeline.replay_duration(info, probe), 10728.06)
        with patch.object(pipeline, "fragment_end", side_effect=[10728.067, 10728.06, 5, None]):
            self.assertIsNone(pipeline.replay_duration(info, probe))
        with patch.object(pipeline, "fragment_end", return_value=10728.06):
            self.assertIsNone(pipeline.replay_duration(dict(info, duration=11000), probe))
            # A repeated segment is still incomplete even with a matching head and clock.
            formats[0]["fragments"][321] = fragments[320]
            self.assertIsNone(pipeline.replay_duration(info, probe))

    @patch.object(pipeline, "fragment_end", return_value=3059.966)
    def test_post_live_clock_requires_both_complete_matching_sequences(self, final_packet):
        from contextlib import nullcontext

        fragments = [{"url": "https://video.googlevideo.com/sq/" + str(n)} for n in range(612)]
        formats = [dict(fragments=fragments, vcodec=c, acodec="aac" if c == "none" else "none", protocol="http_dash_segments")
                   for c in ("none", "avc1")]
        info = dict(requested_formats=formats, duration=3101, live_status="post_live")

        def probe(url):
            return nullcontext(SimpleNamespace(headers={
                "X-Sequence-Num": url.split("/")[-1], "X-Head-Seqnum": "611", "X-Head-Time-Millis": "3054966",
            }))

        self.assertEqual(pipeline.replay_duration(info, probe), 3059.966)
        self.assertEqual(final_packet.call_count, 2)
        self.assertIsNone(pipeline.replay_duration(dict(info, duration=3900), probe))
        self.assertIsNone(pipeline.replay_duration(dict(info, live_status="was_live"), probe))
        final_packet.side_effect = [3059.966, 3055.0]
        self.assertIsNone(pipeline.replay_duration(info, probe))
        final_packet.side_effect = None
        formats[0]["fragments"] = fragments[:-1]
        self.assertIsNone(pipeline.replay_duration(info, probe))
        formats[0]["fragments"] = fragments[1:]
        self.assertIsNone(pipeline.replay_duration(info, probe))

    def test_partial_livestream_with_complete_audio_is_rejected_before_indexing(self):
        def check(video, audio, expected=None, *, post_live=False, confirmed=None):
            def tracks(duration):
                return [] if duration is None else [SimpleNamespace(duration=duration, time_base=1)]

            streams = SimpleNamespace(video=tracks(video), audio=tracks(audio))
            src = SimpleNamespace(streams=streams, duration=max(video or 0, audio or 0) * 1000000)
            av = SimpleNamespace(open=lambda _: nullcontext(src))
            with patch.dict("sys.modules", av=av):
                pipeline.check_youtube_tracks("replay.mp4", expected, post_live=post_live, confirmed=confirmed)

        check(2589.83, 2589.84, expected=2590)
        check(2705, 2705.008617, expected=2700)
        check(3050, 3049.987483, expected=3055)
        check(3865, 3865.01, expected=3852, post_live=True)
        check(3055, 3055.01, expected=3101, post_live=True, confirmed=3054.966)
        check(10728.067, 10728.06, expected=10933, post_live=True, confirmed=10728.06)
        with self.assertRaises(ValueError):
            check(10728.067, 10728.06, expected=10933, post_live=True)
        with self.assertRaises(ValueError):
            check(10721, 10721, expected=10933, post_live=True, confirmed=10728.06)
        for video, audio in [(3055, 3052), (3051, 3051), (3101, 3055), (3055, None)]:
            with self.assertRaises(ValueError):
                check(video, audio, expected=3101, post_live=True, confirmed=3054.966)
        for video, audio in [(3839, 3839), (3865, 3852), (3900, 3900)]:
            with self.subTest(video=video, audio=audio), self.assertRaises(ValueError):
                check(video, audio, expected=3852, post_live=True)
        for video, audio, expected in [(190, 2590, None), (2590, 190, None), (190, 190, 2590),
                                       (3865, 3865.01, 3852),
                                       (2695, 2700, 2700), (2691, 2691, 2700), (60, 60, 65),
                                       (2590, None, None), (None, 2590, None)]:
            with self.subTest(video=video, audio=audio, expected=expected), self.assertRaises(ValueError):
                check(video, audio, expected)

    @patch.dict(os.environ, REEL_LLM_MODEL="test-4", REEL_LLM_PORT="8082")
    def test_model_and_structured_output_survive_incomplete_response_retry(self):
        def reply(content, reason):
            return io.BytesIO(json.dumps({"choices": [
                {"message": {"content": content}, "finish_reason": reason}
            ]}).encode())

        schema = pipeline.object_schema({"title": {"type": "string"}})
        with patch("urllib.request.urlopen", side_effect=[
            reply(None, "length"), reply('{"title":"ज्ञान"}', "stop"),
        ]) as post:
            self.assertEqual(pipeline.ask("ज्ञान", schema, timeout=12), {"title": "ज्ञान"})
        for call, budget in zip(post.call_args_list, (1400, 2400), strict=True):
            request = call.args[0]
            body = json.loads(request.data)
            self.assertEqual(request.full_url, "http://127.0.0.1:8082/v1/chat/completions")
            self.assertEqual(body["model"], "test-4")
            self.assertEqual(body["messages"][0]["content"], "ज्ञान")
            self.assertEqual(body["response_format"]["json_schema"]["schema"], schema)
            self.assertFalse(body["chat_template_kwargs"]["enable_thinking"])
            self.assertEqual(body["max_tokens"], budget)
            self.assertEqual(call.kwargs["timeout"], 12)

    def test_transcript_is_reused_but_topic_outputs_are_separate(self):
        phrases = [[0, 98, "ज्ञान का दान"]]
        with tempfile.TemporaryDirectory() as temp, patch.object(
            topic_discovery, "ask", return_value={"ideas": []}
        ) as ask:
            cache = Path(temp)
            pipeline.save(cache / "transcript.json", phrases)
            for model in ["q3", "q4", "q4", "q3"]:
                with patch.dict(os.environ, REEL_LLM_MODEL=model):
                    original = pipeline.transcript(cache, None)
                    self.assertEqual(original, phrases)
                    topic_discovery.discover_topics(original, "hi", lambda _: None, cache)
            self.assertEqual(ask.call_count, 2)

    def test_full_idea_page_only_revisits_missing_phrases(self):
        calls = []

        def query(prompt, schema):
            ids = schema["properties"]["ideas"]["items"]["properties"]["first"]["enum"]
            calls.append(ids)
            return {"ideas": [{"first": i, "last": i, "idea": str(i)} for i in ids if i not in (4, 9)]
                    if len(ids) == 10 else [{"first": ids[0], "last": ids[0], "idea": str(ids[0])}]}

        rows = [(i, i + 1, f"phrase {i}") for i in range(10)]
        result = topic_discovery.identify(rows, lambda _: None, query)
        self.assertEqual(calls, [list(range(10)), [4], [9]])
        self.assertEqual([a for a, _, _ in result], list(range(10)))

    def test_exact_multiword_hits_stay_in_scope_and_require_verification(self):
        phrases = [(0, 7, "ज्ञान का दान।"), (8, 10, "धन का दान।"),
                   (11, 16, "ज्ञान का दान दो।"), (20, 22, "ज्ञान का दान।")]
        terms = ["Gyan ka daan", "ज्ञान का दान", "दान"]
        picks = pipeline.include_exact_phrases([(-4, 2, 2)], [0, 1, 2], phrases, terms)
        self.assertEqual(picks, [(-5, 0, 0), (-4, 2, 2)])
        verdicts = {"p0": {"label": "unrelated", "quote": ""},
                    "p1": {"label": "direct", "quote": "ज्ञान का दान दो"}}
        with patch.object(pipeline, "ask", return_value=verdicts):
            self.assertEqual(pipeline.verified_candidates(terms[0], picks, phrases), [(-4, 2, 2)])

    def test_hindi_term_expansion_avoids_unrelated_opening_text(self):
        from .topics import search_terms

        with patch("apps.reels.topics.ask", return_value={"terms": ["चिंता"]}) as ask:
            self.assertEqual(search_terms("chinta", "ज्ञान का दान।"), ["chinta", "चिंता"])
            prompt = ask.call_args.args[0]
            self.assertIn("Devanagari", prompt)
            self.assertNotIn("ज्ञान", prompt)

    def test_broken_whisper_output_only_retries_affected_audio(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "gpu.json"
            wav = Path(temp) / "audio.wav"
            with wave.open(str(wav), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", ""))
                audio.writeframes(b"\x01\x00" * 16000 + b"\x02\x00" * 16000)
            first = {"offsets": {"from": 0, "to": 1000}, "text": "दान"}
            second = {"offsets": {"from": 1000, "to": 2000}, "text": "broken"}
            raw = json.dumps({"transcription": [first, second]}, ensure_ascii=False).encode()
            path.write_bytes(raw.replace(b"broken", b"\xe0\xa4"))

            def retry(*args):
                self.assertEqual(args[args.index("-l") + 1], "hi")
                with wave.open(str(args[args.index("-f") + 1])) as stream:
                    self.assertEqual(stream.readframes(32000), b"\x02\x00" * 16000)
                output = args[args.index("-of") + 1]
                pipeline.save(output.with_suffix(".json"), {"transcription": [{"text": "ज्ञान"}]})

            with patch.object(pipeline, "run", side_effect=retry) as run:
                rows = pipeline.read_whisper(path, wav, "hi")
                self.assertEqual(rows, [first, {**second, "text": "ज्ञान"}])
                run.assert_called_once()
                path.write_bytes(raw)
                self.assertEqual(pipeline.read_whisper(path, wav, "hi"), [first, second])
                run.assert_called_once()
