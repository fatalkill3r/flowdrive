import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q

USER = settings.AUTH_USER_MODEL


class Work(models.Model):
    title = models.CharField(max_length=300)
    author = models.CharField(max_length=240, blank=True)
    key = models.CharField(max_length=600, unique=True)
    aliases = models.CharField(max_length=500, blank=True)
    category = models.CharField(max_length=140, blank=True)
    tags = models.CharField(max_length=500, blank=True)

    class Meta:
        permissions = [
            ("record_granth", "Record granth observations"),
            ("review_granth", "Review granth catalogue entries"),
            ("manage_granth", "Approve stock, imports and corrections"),
            ("export_granth", "Export granth reports"),
        ]

    @property
    def code(self):
        return f"G-{self.pk:06}"


class Edition(models.Model):
    work = models.ForeignKey(Work, on_delete=models.PROTECT, related_name="editions")
    key = models.CharField(max_length=64)
    publisher = models.CharField(max_length=240, blank=True)
    language = models.CharField(max_length=80, blank=True)
    edition = models.CharField(max_length=100, blank=True)
    year = models.CharField(max_length=65, blank=True)
    volume = models.CharField(max_length=80, blank=True)
    isbn = models.CharField(max_length=40, blank=True)
    details = models.JSONField(default=dict)
    search = models.TextField()
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["work", "key"], name="granth_unique_edition")]

    @property
    def code(self):
        return f"E-{self.pk:06}"

    @property
    def description(self):
        return (
            " · ".join(
                x for x in (self.publisher, self.language, self.edition, self.year, self.volume) if x
            )
            or "Edition details unknown"
        )

    @property
    def label(self):
        return f"{self.code} · {self.work.title} · {self.description}"


class Holding(models.Model):
    edition = models.ForeignKey(Edition, on_delete=models.PROTECT, related_name="holdings")
    location = models.CharField(max_length=220)
    key = models.CharField(max_length=240)
    quantity = models.PositiveIntegerField(default=0)
    damaged = models.PositiveIntegerField(default=0)
    binding = models.PositiveIntegerField(default=0)
    reserved = models.PositiveIntegerField(default=0)
    updated = models.DateTimeField(auto_now=True)
    verified = models.DateTimeField(null=True)
    revision = models.PositiveIntegerField(default=0)

    @property
    def available(self):
        return self.quantity - self.damaged - self.binding - self.reserved

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["edition", "key"], name="granth_one_shelf"),
            models.CheckConstraint(
                condition=Q(quantity__gte=F("damaged") + F("binding") + F("reserved")),
                name="granth_valid_totals",
            ),
        ]
        ordering = ["location"]


class Batch(models.Model):
    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    owner = models.ForeignKey(USER, on_delete=models.PROTECT)
    kind = models.CharField(max_length=14)
    name = models.CharField(max_length=255)
    state = models.CharField(max_length=20, db_index=True, default="queued")
    payload = models.JSONField(default=dict)
    message = models.CharField(max_length=500, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-pk"]


class Entry(models.Model):
    STATES = [
        (k, k.title())
        for k in ["queued", "scanning", "ready", "failed", "pending", "returned", "approved", "skipped", "grouped"]
    ]
    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    owner = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="granth_entries")
    reviewer = models.ForeignKey(
        USER, on_delete=models.PROTECT, null=True, related_name="granth_reviews"
    )
    edition = models.ForeignKey(Edition, null=True, on_delete=models.PROTECT, related_name="entries")
    batch = models.ForeignKey(Batch, null=True, on_delete=models.PROTECT, related_name="entries")
    state = models.CharField(max_length=15, choices=STATES, db_index=True, default="ready")
    mode = models.CharField(max_length=16, default="count")
    data = models.JSONField(default=dict)
    baseline = models.JSONField(default=dict)
    ocr = models.JSONField(default=dict)
    language = models.CharField(max_length=12, default="hin")
    message = models.CharField(max_length=500, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-pk"]

    @property
    def name(self):
        return self.data.get("title") or self.data.get("source_name") or f"Entry {self.pk}"

    @property
    def locked(self):
        return self.state in ("approved", "skipped", "grouped")


class Asset(models.Model):
    entry = models.ForeignKey(Entry, on_delete=models.CASCADE, related_name="assets")
    kind = models.CharField(max_length=16)
    name = models.CharField(max_length=255)
    checksum = models.CharField(max_length=64, db_index=True)
    size = models.PositiveBigIntegerField()
    storage_path = models.CharField(max_length=110, blank=True)
    drive_file = models.ForeignKey("files.File", null=True, on_delete=models.SET_NULL)
    text = models.TextField(blank=True)
    method = models.CharField(max_length=100, blank=True)
    confidence = models.IntegerField(null=True)
    warning = models.CharField(max_length=200, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)

    @property
    def is_pdf(self):
        return self.kind == "PDF"


class Movement(models.Model):
    holding = models.ForeignKey(Holding, on_delete=models.PROTECT, related_name="movements")
    entry = models.ForeignKey(Entry, on_delete=models.PROTECT, related_name="movements")
    before = models.JSONField()
    after = models.JSONField()
    created = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(fields=["entry", "holding"], name="granth_single_posting")
        ]


class Revision(models.Model):
    entry = models.ForeignKey(Entry, on_delete=models.PROTECT, related_name="history")
    actor = models.ForeignKey(USER, on_delete=models.PROTECT)
    action = models.CharField(max_length=30)
    details = models.JSONField(default=dict)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-pk"]


class PhotoMember(models.Model):
    """Restoration point for each original draft, including the one used for review."""

    original = models.OneToOneField(Entry, related_name="photo_member", on_delete=models.PROTECT)
    combined = models.ForeignKey(Entry, related_name="photo_members", on_delete=models.PROTECT)
    asset = models.OneToOneField(Asset, related_name="photo_member", on_delete=models.PROTECT)
    before = models.JSONField()
