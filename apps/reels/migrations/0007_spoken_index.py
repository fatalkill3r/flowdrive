from django.db import migrations

TABLE = "reels_transcriptpassage"
INDEX = "reels_spoken_fts"


class Migration(migrations.Migration):
    dependencies = [("reels","0006_reelclip_effects_transcript_transcriptpassage")]
    operations = [migrations.RunSQL([
        f"""CREATE VIRTUAL TABLE {INDEX} USING fts5(searchable, tokenize="unicode61 remove_diacritics 0 categories 'L* N* M*'")""",
        f"CREATE TRIGGER reels_spoken_add AFTER INSERT ON {TABLE} BEGIN INSERT INTO {INDEX}(rowid, searchable) VALUES(NEW.id,NEW.searchable); END",
        f"CREATE TRIGGER reels_spoken_remove AFTER DELETE ON {TABLE} BEGIN DELETE FROM {INDEX} WHERE rowid=OLD.id; END",
        f"CREATE TRIGGER reels_spoken_update AFTER UPDATE OF searchable ON {TABLE} BEGIN UPDATE {INDEX} SET searchable=NEW.searchable WHERE rowid=NEW.id; END",
        f"INSERT INTO {INDEX}(rowid,searchable) SELECT id,searchable FROM {TABLE}",
    ], ["DROP TRIGGER reels_spoken_add","DROP TRIGGER reels_spoken_remove","DROP TRIGGER reels_spoken_update",f"DROP TABLE {INDEX}"])]
