import uuid

from django.db import models


class AudienceDay(models.Model):
    clip = models.ForeignKey(
        "reels.ReelClip", on_delete=models.CASCADE, related_name="audience_days"
    )
    day = models.DateField(db_index=True)
    source = models.CharField(max_length=16)
    device = models.CharField(max_length=12)
    country = models.CharField(max_length=2, blank=True, default="")
    opens = models.PositiveIntegerField(default=0)
    views = models.PositiveIntegerField(default=0)
    viewers = models.PositiveIntegerField(default=0)
    completed = models.PositiveIntegerField(default=0)
    watched_ms = models.PositiveBigIntegerField(default=0)
    downloads = models.PositiveIntegerField(default=0)
    zip_downloads = models.PositiveIntegerField(default=0)
    retention = models.JSONField(default=list)

    class Meta:
        permissions = [
            ("view_platform_analytics", "View platform analytics and user activity")
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["clip", "day", "source", "device", "country"],
                name="reel_audience_day",
            )
        ]


class AudienceVisit(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    clip = models.ForeignKey("reels.ReelClip", on_delete=models.CASCADE)
    day = models.DateField()
    visitor = models.CharField(max_length=64)
    source = models.CharField(max_length=16)
    device = models.CharField(max_length=12)
    country = models.CharField(max_length=2, blank=True, default="")
    last_seen = models.DateTimeField(db_index=True)
    ranges = models.JSONField(default=list)
    qualified = models.BooleanField(default=False)
    last_download = models.DateTimeField(null=True)
    last_zip = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["clip", "day", "visitor", "last_seen"])]


class NetworkPolicy(models.Model):
    enabled = models.BooleanField(default=False)


class NetworkSample(models.Model):
    at = models.DateTimeField(db_index=True)
    address = models.GenericIPAddressField()
    kind = models.CharField(max_length=25)
    clip = models.ForeignKey("reels.ReelClip", null=True, on_delete=models.CASCADE)
    actor = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL)
