from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("reels", "0013_channel_download_retries")]
    # This is a derived index, filled by rebuild_spoken_search for existing rows
    # and in the same transaction as publish() for future recordings.
    operations = [migrations.RunSQL([
        """CREATE VIRTUAL TABLE reels_spoken_sounds USING fts5(
            owned, window, tokenize="unicode61 remove_diacritics 0 categories 'L* N* M*'")""",
        "CREATE VIRTUAL TABLE reels_spoken_vocab USING fts5vocab(reels_spoken_sounds, 'row')",
        """CREATE TRIGGER reels_sounds_remove AFTER DELETE ON reels_transcriptpassage
           BEGIN DELETE FROM reels_spoken_sounds WHERE rowid=OLD.id; END""",
        """CREATE TRIGGER reels_sounds_invalidate AFTER UPDATE OF searchable ON reels_transcriptpassage
           BEGIN DELETE FROM reels_spoken_sounds WHERE rowid=OLD.id; END""",
    ], [
        "DROP TRIGGER reels_sounds_remove", "DROP TRIGGER reels_sounds_invalidate",
        "DROP TABLE reels_spoken_vocab", "DROP TABLE reels_spoken_sounds",
    ])]
