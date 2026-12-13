from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q

from apps.files.models import Folder
from apps.files.services.metadata import unique_name
from apps.sharing.services.permissions import studio_scope
from .models import ReelJob

SHARED = "shared"
PERSONAL = "personal"
LABELS = {SHARED: "Shared Reels", PERSONAL: "My Reels"}


def check_source(scope, user, source):
    if scope == SHARED and source and studio_scope(source.folder) != SHARED:
        raise ValidationError("This recording is outside Shared Reels. Choose My Reels for your own recording, or a writable folder in its shared tree.")
    if scope == PERSONAL and source and source.owner_id != user.pk and studio_scope(source.folder) != SHARED:
        raise ValidationError("This recording belongs to another user. Choose a writable folder in its shared tree.")


def destination_scope(value, user, source=None, folder=None):
    if folder:
        scope = studio_scope(folder)
        if scope == PERSONAL and folder.owner_id != user.pk:
            raise ValidationError("Choose your own My Reels folder.")
    else:
        scope = value or SHARED
        if scope not in LABELS:
            raise ValidationError("Choose an available reel destination.")
    check_source(scope, user, source)
    return scope


def workspace_root(user, scope):
    roots = Folder.objects.active().filter(studio_root=scope)
    if scope == PERSONAL:
        roots = roots.filter(owner=user)
    root = roots.first()
    if root:
        return root
    owner = user if scope == PERSONAL else get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("pk").first()
    if not owner:
        raise ValidationError("An active superuser is needed to initialize Shared Reels.")
    with transaction.atomic():
        # Serialize first-use creation across workers, including on SQLite.
        get_user_model().objects.filter(pk=owner.pk).update(is_active=F("is_active"))
        root = roots.first()
        if root:
            return root
        name = unique_name(Folder, owner, "parent", None, LABELS[scope], "name")
        return Folder.objects.create(studio_root=scope, owner=owner, name=name)


def team_folder_ids():
    ids = set()
    level = list(Folder.objects.active().filter(studio_root=SHARED).values_list("pk", flat=True))
    while level:
        ids.update(level)
        level = list(Folder.objects.active().filter(parent_id__in=level).values_list("pk", flat=True))
    return ids


def team_jobs():
    ids = team_folder_ids()
    source = Q(source__isnull=True) & ~Q(youtube_id="") | Q(source__folder_id__in=ids, source__is_deleted=False, source_checksum=F("source__checksum"))
    destination = Q(destination_id__in=ids) | Q(destination=None, auto_folder=True)
    return ReelJob.objects.filter(source, destination, workspace=SHARED)


def visible_jobs(user):
    own = Q(creator=user)
    if user.has_perm("reels.use_reel_studio"):
        own |= Q(pk__in=team_jobs().values("pk"))
    return ReelJob.objects.filter(own)
