import os

from whitenoise.storage import CompressedManifestStaticFilesStorage


class PublicStaticFilesStorage(CompressedManifestStaticFilesStorage):
    def compress_files(self, paths):
        for source, compressed in super().compress_files(paths):
            # WhiteNoise creates sidecars directly, outside Django's file permission handling.
            os.chmod(self.path(compressed), self.file_permissions_mode)
            yield source, compressed
