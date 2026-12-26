"""Downloader integration tests for the separate Studio interpreter."""

import sys
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch


@skipUnless(all(find_spec(name) for name in ("av", "cv2", "yt_dlp")), "Requires Studio media tools")
class ReplayDownloadTests(TestCase):
    def setUp(self):
        with patch.object(sys, "path", [str(Path(__file__).parent), *sys.path]):
            import engine
        from yt_dlp.utils import DownloadError

        self.engine = engine
        self.error = DownloadError
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.options = {"youtube": "abcdefghijk", "max_bytes": 5000}
        self.fragment_error = "[download] Got error: HTTP Error 403: Forbidden. Giving up after 3 retries"

    def simulate(self, failures, status="post_live"):
        from yt_dlp import YoutubeDL

        attempts = []

        def extract(dl, url, download):
            self.assertTrue(download)
            info = {"live_status": status, "duration": 10933}
            self.assertIsNone(dl.params["match_filter"](info))
            target = Path(dl.params["outtmpl"]["default"].replace("%(ext)s", "mp4"))
            self.assertFalse(target.exists())
            attempts.append(target)
            if len(attempts) <= len(failures):
                target.write_bytes(b"incomplete")
                raise self.error(failures[len(attempts) - 1])
            target.write_bytes(b"recovered")
            return info

        self.attempts = attempts
        with patch.object(YoutubeDL, "extract_info", extract), patch.object(
            self.engine, "verify_download"
        ) as verify, patch.object(self.engine, "youtube_metadata"):
            source, _ = self.engine.download(self.work, self.options)
            verify.assert_called_once()
            self.assertEqual(source.read_bytes(), b"recovered")

    def test_post_live_fragment_refresh_uses_clean_path(self):
        self.simulate([self.fragment_error])
        self.assertEqual(len(self.attempts), 2)
        self.assertNotEqual(*self.attempts)
        self.assertFalse(any(path.parent.exists() for path in self.attempts))

    def test_refresh_only_once_and_only_for_replay_fragment_errors(self):
        for errors, status in [
            ([self.fragment_error] * 2, "post_live"),
            ([self.fragment_error], "not_live"),
            (["[youtube] Video unavailable"], "post_live"),
        ]:
            with self.subTest(status=status, errors=errors), self.assertRaises(self.error):
                self.simulate(errors, status)
            self.assertEqual(len(self.attempts), len(errors))
            self.assertFalse((self.work / "download.mp4").exists())
