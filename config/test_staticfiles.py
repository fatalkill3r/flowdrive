from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase

from .staticfiles import PublicStaticFilesStorage


class StaticAssetTests(SimpleTestCase):
    def test_compressed_files_inherit_public_storage_permissions(self):
        with TemporaryDirectory() as root:
            storage = PublicStaticFilesStorage(location=root, file_permissions_mode=0o644)
            asset = Path(root, "studio.css")
            asset.write_text(".studio{display:grid}\n" * 100)
            gzip = asset.with_suffix(".css.gz")
            gzip.touch(mode=0o600)
            outputs = list(storage.compress_files([asset.name]))
            self.assertIn((asset.name, gzip.name), outputs)
            for _, filename in outputs:
                self.assertEqual(Path(root, filename).stat().st_mode & 0o777, 0o644)
