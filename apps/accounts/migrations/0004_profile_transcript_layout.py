from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0003_profile_reel_delivery_email")]
    operations = [
        migrations.AddField(
            model_name="profile",
            name="transcript_layout",
            field=models.CharField(
                choices=[("timed", "Timed lines"), ("paragraphs", "Paragraphs")],
                default="timed",
                max_length=10,
            ),
        ),
    ]
