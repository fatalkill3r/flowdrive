from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("reels", "0014_spoken_sounds")]

    operations = [
        migrations.AddField(
            model_name="reeljob",
            name="manual_format",
            field=models.CharField(blank=True, db_default="", default="", max_length=10),
        ),
    ]
