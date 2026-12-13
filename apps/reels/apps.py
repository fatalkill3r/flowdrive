from django.apps import AppConfig
from django.db.models.signals import post_delete


def release_recording(sender, instance, **kwargs):
    if not instance.youtube_id:
        return
    from django.db import transaction
    from .models import Transcript
    from .transcripts import private_media

    def cleanup():
        if not Transcript.objects.filter(
            owner_id=instance.owner_id, youtube_id=instance.youtube_id, digest=instance.digest
        ).exists():
            private_media(instance).unlink(missing_ok=True)

    transaction.on_commit(cleanup)


class ReelsConfig(AppConfig):
    name = "apps.reels"

    def ready(self):
        post_delete.connect(
            release_recording, sender=self.get_model("Transcript"), dispatch_uid="release_private_recording"
        )
