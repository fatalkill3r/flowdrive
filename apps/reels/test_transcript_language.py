from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock
import wave

from .youtube_language import native_caption_urls, original_language


class SourceLanguageTests(TestCase):
    def test_caption_translation_and_dub_are_ignored(self):
        hi = "https://example.test/captions?lang=hi"
        en = hi + "&tlang=en"
        info = {
            "language": "en",
            "formats": [
                {"language": "en", "acodec": "aac", "language_preference": 5},
                {"language": "hi-IN", "acodec": "opus", "language_preference": 10},
            ],
            "automatic_captions": {
                "en": [{"url": en, "ext": "json3"}],
                "hi-orig": [{"url": hi, "ext": "json3"}],
            },
            "subtitles": {"hi": [{"url": en, "ext": "json3"}]},
        }
        self.assertEqual(original_language(info), "hi")
        self.assertEqual(list(native_caption_urls(info, "hi")), [hi])
        self.assertEqual(list(native_caption_urls(info, "en")), [])

    def test_unknown_language_and_english_original(self):
        url = "https://example.test/captions?lang=en-US"
        info = {"subtitles": {"en-US": [{"url": url, "ext": "json3"}]}}
        self.assertEqual(list(native_caption_urls(info, original_language(info))), [])
        info["automatic_captions"] = {"en-orig": []}
        self.assertEqual(list(native_caption_urls(info, original_language(info))), [url])

    @skipUnless(find_spec("numpy"), "Requires the Studio media environment")
    def test_talk_outvotes_an_introduction_in_another_language(self):
        from .pipeline import detect_spoken_language
        import numpy as np

        with TemporaryDirectory() as temp:
            path = Path(temp) / "speech.wav"
            with wave.open(str(path), "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", ""))
                f.writeframes(np.full(95 * 16000, 1500, dtype="<i2").tobytes())
            model = Mock()
            model.detect_language.side_effect = [("en", .96, []), ("hi", .7, []), ("hi", .82, [])]
            self.assertEqual(detect_spoken_language(path, model), "hi")
            model.detect_language.side_effect = [("en", .8, []), ("hi", .7, []), ("gu", .82, [])]
            self.assertEqual(detect_spoken_language(path, model), "auto")
