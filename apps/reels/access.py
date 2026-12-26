import re
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q

from apps.files.models import File, Folder
from apps.files.services.metadata import unique_name
from apps.sharing.selectors.shared_items import accessible_ids
from apps.sharing.services.permissions import can_edit, studio_scope, within_same_shared_tree

from .design import SERIES
from .models import YouTubeRecording
from .workspaces import check_source, workspace_root

PRESETS = SERIES

LANGUAGES = {"auto": "Auto-detect", "hi": "Hindi", "en": "English"}
JAIN_LECTURES = "UCj_kXcjqYyQepzonmM2Zc_g"
EXTENSIONS = {"mp4", "m4v", "webm", "mov", "mkv", "avi", "mpeg", "mpg", "mts", "m2ts", "3gp"}


def is_video(item):
    return item.extension.lower() in EXTENSIONS or item.mime_type.startswith("video/")


def youtube_recording(value):
    try:
        url = urlsplit(value.strip())
        query = parse_qs(url.query)
        host = url.hostname
        if url.scheme not in ("https", "http") or url.username or url.password or url.port:
            raise ValueError
        key = ""
        if host == "youtu.be":
            key = url.path.strip("/")
        elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
            if url.path == "/watch":
                key = query.get("v", [""])[0]
            elif re.fullmatch(r"/(?:shorts|live|embed)/[^/]+/?", url.path):
                key = url.path.strip("/").split("/")[1]
        if not re.fullmatch(r"[\w-]{11}", key, re.ASCII):
            raise ValueError
    except ValueError:
        raise ValidationError("Enter a link to a single YouTube video or recorded livestream.")
    t = query.get("t", ["0"])[0].removesuffix("s")
    return key, int(t) if re.fullmatch(r"\d{1,8}", t) else 0


def eligible(user, source):
    return bool(source and is_video(source) and can_edit(user, source))


def writable(user, source, folder):
    if not folder or not can_edit(user, folder):
        return False
    if source and source.owner_id != user.pk:
        if studio_scope(source.folder) == "shared":
            scope = studio_scope(folder)
            if scope == "shared" or (scope == "personal" and folder.owner_id == user.pk):
                return True
        return folder.owner_id == source.owner_id and within_same_shared_tree(user, source, folder)
    return True


def choices(user):
    files, folders = accessible_ids(user)
    videos = (
        File.objects.active()
        .filter(Q(owner=user) | Q(pk__in=files))
        .filter(Q(extension__in=EXTENSIONS) | Q(mime_type__startswith="video/"))
        .select_related("owner", "folder")
    )
    return [v for v in videos if eligible(user, v)], destination_choices(user, folders)


def destination_choices(user, shared_ids=None):
    if shared_ids is None:
        _, shared_ids = accessible_ids(user)
    destinations = Folder.objects.active().filter(Q(owner=user) | Q(pk__in=shared_ids)).select_related("owner", "parent")
    return [f for f in destinations if can_edit(user, f)]


def require_access(job, *, destination=True, actor=None):
    user = actor or job.creator
    if job.workspace == "shared":
        if job.source_id and studio_scope(job.source.folder) != "shared":
            raise PermissionDenied("The recording is no longer in Shared Reels.")
        if job.destination_id and studio_scope(job.destination) != "shared":
            raise PermissionDenied("The destination is no longer in Shared Reels.")
        if actor is None and job.destination_id:
            user = job.destination.owner
    elif actor and actor.pk != job.creator_id:
        raise PermissionDenied
    if not user.is_active or not user.has_perm("reels.use_reel_studio"):
        raise PermissionDenied("Account access has changed.")
    if not job.youtube_id:
        if not eligible(user, job.source):
            raise PermissionDenied("Access to the source video has changed.")
        if job.source.checksum != job.source_checksum:
            raise PermissionDenied("The source video has a newer version. Start a new batch.")
    if destination and not writable(user, job.source, job.destination):
        raise PermissionDenied("The destination was removed or is no longer writable.")


def folder_name(title):
    return re.sub(r"[/\\\x00-\x1f]", " ", title).strip(". ")[:180] or "Recording"


def remember_channel(video_id, channel_id, name):
    if video_id and channel_id and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
        defaults = {"channel_id": channel_id, "channel_name": (name or channel_id)[:255]}
        if name:
            YouTubeRecording.objects.update_or_create(video_id=video_id, defaults=defaults)
        else:
            YouTubeRecording.objects.get_or_create(video_id=video_id, defaults=defaults)


def channel_folder(root, recording):
    children = root.children.active().filter(owner_id=root.owner_id)
    existing = children.filter(reel_channel_id=recording.channel_id).first()
    if existing:
        return existing
    name = folder_name(recording.channel_name)
    if children.filter(name__iexact=name).exists():
        name = unique_name(Folder, root.owner, "parent", root, f"{name} ({recording.channel_id})", "name")
    return Folder.objects.create(parent=root, owner_id=root.owner_id, name=name, reel_channel_id=recording.channel_id)


def long_destination(user, source, parent):
    # On retries the project already points at the output directory.
    if parent.name == "Long Videos":
        return parent
    folder = parent.children.active().filter(owner=parent.owner, name__iexact="Long Videos").first()
    if not folder:
        folder = Folder.objects.create(owner=parent.owner, parent=parent, name="Long Videos")
    if not writable(user, source, folder):
        raise ValidationError("The Long Videos folder is no longer writable.")
    return folder


def default_destination(user, source, title, youtube_id="", *, workspace=""):
    check_source(workspace, user, source)
    parent = None
    if source and source.owner_id != user.pk:
        parent = source.folder
        if not writable(user, source, parent):
            raise ValidationError("Choose a writable folder in the shared source tree.")
    owner = parent.owner if parent else user
    if not youtube_id and source:
        clip = getattr(source, "reel_clip", None)
        if clip and str(clip.output_key) == source.stored_name:
            youtube_id = clip.job.youtube_id
    recording = YouTubeRecording.objects.filter(pk=youtube_id).first() if youtube_id else None

    def child_folder(parent, name):
        folders = Folder.objects.active().filter(owner=owner, parent=parent)
        base = name
        suffix = 1
        child = folders.filter(name__iexact=name).first()
        while child and child.reel_channel_id:
            name = f"{base} (recording {suffix})"
            suffix += 1
            child = folders.filter(name__iexact=name).first()
        child = child or Folder.objects.create(owner=owner, parent=parent, name=name)
        if not writable(user, source, child):
            raise ValidationError("The suggested destination is unavailable. Choose another folder.")
        return child

    root = workspace_root(user, workspace) if workspace else child_folder(parent, "Reels")
    owner = root.owner
    if recording:
        root = channel_folder(root, recording)
        if not writable(user, source, root):
            raise ValidationError("The channel folder is unavailable. Choose another folder.")
    return child_folder(root, folder_name(title))
