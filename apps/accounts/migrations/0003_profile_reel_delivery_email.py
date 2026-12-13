from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0002_temporary_password")]
    operations = [
        migrations.AddField(
            model_name="profile",
            name="reel_delivery_email",
            field=models.EmailField(blank=True, default="", max_length=254),
        ),
    ]
