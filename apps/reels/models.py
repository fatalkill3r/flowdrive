import uuid

from django.utils import timezone
from django.conf import settings
from django.db import models


class YouTubeRecording(models.Model):
    video_id = models.CharField(primary_key=True, max_length=11)
    channel_id = models.CharField(max_length=24)
    channel_name = models.CharField(max_length=255)


class ReelJob(models.Model):
    class Meta:
        permissions = [("use_reel_studio", "Can use Reel Studio and collaborate on shared reels")]

    class State(models.TextChoices):
        QUEUED = "queued", "Queued"
        PREPARING = "preparing", "Finding passages"
        REVIEW = "review", "Ready for review"
        OFFLINE = "offline", "Saved draft • restore preview"
        APPROVED = "approved", "Queued for rendering"
        RENDERING = "rendering", "Rendering"
        SAVED = "saved", "Saved to DhruvDrive"
        FAILED = "failed", "Needs attention"
        EXPIRED = "expired", "Draft expired"
        CANCELLING = "cancelling", "Cancelling"
        CANCELLED = "cancelled", "Cancelled"
        DELETING = "deleting", "Deleting draft"
        EMPTY = "empty", "No more distinct clips"
        TOPICS = "topics", "Topics ready to review"

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    creator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    workspace = models.CharField(max_length=8, blank=True, default="", db_index=True)
    last_editor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    source = models.ForeignKey("files.File", null=True, on_delete=models.SET_NULL)
    source_checksum = models.CharField(max_length=64, blank=True)
    youtube_id = models.CharField(max_length=11, blank=True)
    hint = models.PositiveIntegerField(default=0)
    title = models.CharField(max_length=255)
    destination = models.ForeignKey("files.Folder", null=True, on_delete=models.SET_NULL)
    auto_folder = models.BooleanField(default=False)
    requested = models.PositiveSmallIntegerField(default=3)
    # Blank keeps the short-reel contract for all existing and automated projects.
    manual_format = models.CharField(max_length=10, default="", blank=True, db_default="")
    workflow = models.CharField(max_length=12, blank=True, default="")
    topic = models.CharField(max_length=500, blank=True)
    preset = models.CharField(max_length=16, default="plain")
    language = models.CharField(max_length=4, default="auto")
    duration = models.FloatField(default=0)
    revision = models.PositiveIntegerField(default=0)
    draft_at = models.DateTimeField(null=True)
    indexed_youtube_digest = models.CharField(max_length=64, blank=True)
    media_digest = models.CharField(max_length=64, blank=True)
    template_snapshot = models.JSONField(default=dict, blank=True)
    style_snapshot = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=12, choices=State.choices, default=State.QUEUED, db_index=True)
    detail = models.CharField(max_length=500, blank=True)
    archived = models.BooleanField(default=False)
    # Keep the origin UUID even if the creator later deletes the original draft.
    followup_of = models.UUIDField(null=True, blank=True)
    excluded_ranges = models.JSONField(default=list, blank=True)
    work_phase = models.CharField(max_length=10, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    @property
    def status_label(self):
        if self.manual_format and self.state == self.State.REVIEW and not self.draft_at:
            return "Ready to edit"
        if self.workflow == "manual" and self.state == self.State.PREPARING:
            return "Preparing recording"
        if self.state == self.State.REVIEW and self.draft_at:
            return "Saved draft"
        return self.get_state_display()


from .effects import new_effects, finished_frames


class ReelClip(models.Model):
    effects = models.JSONField(default=new_effects, blank=True)
    job = models.ForeignKey(ReelJob, on_delete=models.CASCADE, related_name="clips")
    number = models.PositiveSmallIntegerField()
    title = models.CharField(max_length=100)
    start = models.FloatField()
    end = models.FloatField()
    center = models.FloatField(default=50)
    cover = models.FloatField(default=0)
    ranges = models.JSONField(null=True)
    template_snapshot = models.JSONField(default=dict, blank=True)
    sound_override = models.JSONField(null=True, blank=True)
    exposure = models.FloatField(default=0)

    @property
    def kept(self):
        if self.ranges is not None:
            return self.ranges
        return [[round(self.start * 1000), round(self.end * 1000)]]

    @property
    def runtime(self):
        return sum(end - start for start, end in self.kept) / 1000

    @property
    def finished_runtime(self):
        return finished_frames(self.kept, self.effects) / 30

    excerpt = models.TextField(blank=True)
    included = models.BooleanField(default=True)
    output_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    output = models.OneToOneField(
        "files.File", null=True, on_delete=models.SET_NULL, related_name="reel_clip"
    )
    saved_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["number"]
        constraints = [models.UniqueConstraint(fields=["job", "number"], name="unique_reel_number")]


class ReelTemplate(models.Model):
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    design = models.JSONField()
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower("name"), "owner", name="unique_reel_template_name"
            )
        ]


class ReelAnalysis(models.Model):
    job = models.ForeignKey(ReelJob, on_delete=models.CASCADE, related_name="analyses")
    kind = models.CharField(max_length=12)
    revision = models.PositiveIntegerField(default=0)
    parameters = models.JSONField(default=dict)
    status = models.CharField(max_length=12, default="queued", db_index=True)
    result = models.JSONField(default=dict)
    created = models.DateTimeField(auto_now_add=True)


class ReelTopic(models.Model):
    scan = models.ForeignKey(ReelJob, on_delete=models.CASCADE, related_name="discovered_topics")
    title = models.CharField(max_length=100)
    takeaway = models.CharField(max_length=350)
    ranges = models.JSONField()
    excerpt = models.TextField()
    selected = models.BooleanField(default=False)
    batch = models.ForeignKey(ReelJob, null=True, on_delete=models.SET_NULL, related_name="chosen_topics")

    class Meta:
        ordering = ["pk"]


class Transcript(models.Model):
    key = models.CharField(max_length=220, unique=True)
    source = models.ForeignKey("files.File", null=True, on_delete=models.CASCADE)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.CASCADE)
    youtube_id = models.CharField(max_length=11, blank=True)
    digest = models.CharField(max_length=64)
    language = models.CharField(max_length=10)
    title = models.CharField(max_length=255)
    duration = models.FloatField(default=0)
    status = models.CharField(max_length=12, default="queued", db_index=True)
    provenance = models.CharField(max_length=32, blank=True)
    segments = models.JSONField(default=list)
    captions = models.JSONField(null=True)
    retry_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)


class TranscriptPassage(models.Model):
    transcript = models.ForeignKey(Transcript, related_name="passages", on_delete=models.CASCADE)
    position = models.PositiveIntegerField()
    start = models.PositiveIntegerField()
    end = models.PositiveIntegerField()
    text = models.TextField()
    searchable = models.TextField()
    prefix_length = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["transcript","position"], name="transcript_position")]


class ChannelAutomation(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel_id = models.CharField(max_length=24)
    name = models.CharField(max_length=200)
    enabled = models.BooleanField(default=True)
    destination = models.ForeignKey("files.Folder", null=True, on_delete=models.SET_NULL)
    options = models.JSONField(default=dict)
    anchors = models.JSONField(default=list)
    created = models.DateTimeField(auto_now_add=True)
    last_checked = models.DateTimeField(null=True)
    next_check = models.DateTimeField(default=timezone.now)
    error = models.CharField(max_length=350, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "channel_id"], name="reel_monitor_channel")]


class ChannelUpload(models.Model):
    monitor = models.ForeignKey(ChannelAutomation, on_delete=models.CASCADE, related_name="uploads")
    video_id = models.CharField(max_length=11)
    title = models.CharField(max_length=255)
    options = models.JSONField(default=dict)
    job = models.OneToOneField(ReelJob, null=True, on_delete=models.SET_NULL, related_name="channel_upload")
    state = models.CharField(max_length=20, default="detected", db_index=True)
    detail = models.CharField(max_length=350, blank=True)
    next_attempt = models.DateTimeField(default=timezone.now)
    download_retries = models.PositiveSmallIntegerField(default=0, db_default=0)
    links = models.JSONField(default=list)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["monitor", "video_id"], name="reel_monitor_upload")]


class ReelDelivery(models.Model):
    upload = models.ForeignKey(ChannelUpload, on_delete=models.CASCADE, related_name="deliveries")
    recipient = models.EmailField()
    state = models.CharField(max_length=12, default="pending")
    sent_at = models.DateTimeField(null=True)
    detail = models.CharField(max_length=250, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["upload", "recipient"], name="reel_upload_recipient")]
