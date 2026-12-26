"""Inventory evidence is private. Drive references retain the original file's ACL."""

import hashlib
import uuid
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F
from django.http import Http404
from PIL import Image

from apps.accounts.models import Profile
from apps.files.models import File, Folder
from apps.files.services.storage import (
    StorageError,
    _safe_path,
    open_file,
    physical_delete,
    save_file,
)
from apps.sharing.services.permissions import can_edit, can_preview

from .models import Asset, Batch, Entry
from .recognition import LANGS, PHOTO_KINDS, image_of

MB = 1024 * 1024
MAX_FILES = 100


def path_for(asset, user):
    if asset.storage_path:
        item = asset
    else:
        item = asset.drive_file
        if not item or not can_preview(user, item):
            raise PermissionDenied
        if item.checksum != asset.checksum:
            raise ValidationError("The linked PDF has changed. Scan its current version again.")
    try:
        with open_file(item) as stream:
            return Path(stream.name)
    except FileNotFoundError:
        raise Http404 from None


def can_inspect(user, entry):
    return user.has_perm("granth.view_work") and (
        entry.state == "approved" or entry.owner_id == user.pk or user.has_perm("granth.review_granth")
    )


def unpack(upload):
    if upload.size > 100 * MB:
        raise ValidationError("Keep a ZIP below 100 MB.")
    with zipfile.ZipFile(upload) as z:
        files = [
            f
            for f in z.infolist()
            if not f.is_dir()
            and not f.filename.startswith("__MACOSX/")
            and not Path(f.filename).name.startswith(".")
        ]
        if not 1 <= len(files) <= MAX_FILES or sum(f.file_size for f in files) > 160 * MB:
            raise ValidationError("Use 1–100 books and up to 160 MB of unpacked files per ZIP.")
        for info in files:
            if info.file_size > 24 * MB:
                raise ValidationError("A ZIP member exceeds 24 MB.")
            name = Path(info.filename).name
            yield ContentFile(z.read(info), name=name)


def validate_upload(f, kind):
    if kind == "PDF":
        if f.size > 100 * MB or not f.read(5) == b"%PDF-":
            raise ValidationError("Choose a valid PDF up to 100 MB.")
    else:
        if f.size > 24 * MB:
            raise ValidationError("Each photograph can be up to 24 MB.")
        try:
            image_of(f)
        except (OSError, ValueError, Image.DecompressionBombError):
            raise ValidationError(
                "Use a readable JPEG, HEIC, PNG or WebP photo up to 42 megapixels."
            ) from None
    f.seek(0)


@contextmanager
def stage_upload(upload):
    # Finish the slow copy to the storage volume before taking the SQLite write lock.
    storage_key = str(uuid.uuid4())
    partial = _safe_path(Path(storage_key[:2]) / ("." + storage_key + ".part"))
    partial.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    try:
        with partial.open("xb") as destination:
            for chunk in upload.chunks():
                digest.update(chunk)
                destination.write(chunk)
        if partial.stat().st_size != upload.size:
            raise StorageError("Copy interrupted. Retry this upload.")
        yield storage_key, partial, digest.hexdigest()
    finally:
        partial.unlink(missing_ok=True)


def queue_files(request, token):
    lang = request.POST.get("language", "hin")
    if lang not in LANGS:
        raise ValidationError("Select a supported OCR language.")
    mode = request.POST.get("source", "book")
    if mode not in ("book", "manual", "bulk", "drive"):
        raise ValidationError("Invalid collection method.")
    if mode in ("bulk", "drive") and not request.user.has_perm("granth.review_granth"):
        raise PermissionDenied
    if mode == "manual":
        return Entry.objects.get_or_create(
            uuid=token, owner=request.user, defaults={"data": {}, "language": lang}
        )[0]
    grouped = []
    if mode == "drive":
        folder = request.POST.get("folder")
        pdfs = File.objects.active().filter(owner=request.user, extension__iexact="pdf")
        if folder:
            root = Folder.objects.active().get(owner=request.user, uuid=folder)
            seen = {root.pk}
            branch = seen
            while branch:
                branch = (
                    set(
                        Folder.objects.active()
                        .filter(parent_id__in=branch, owner=request.user)
                        .values_list("pk", flat=True)
                    )
                    - seen
                )
                seen.update(branch)
            pdfs = pdfs.filter(folder_id__in=seen)
        else:
            pdfs = pdfs.filter(uuid__in=request.POST.getlist("pdf"))
        grouped = [[("PDF", x)] for x in pdfs.order_by("pk").iterator()]
    elif mode == "bulk":
        uploads = request.FILES.getlist("books")
        if sum(f.size for f in uploads) > 160 * MB:
            raise ValidationError("Use batches under 160 MB.")
        if len(uploads) == 1 and uploads[0].name.lower().endswith(".zip"):
            uploads = list(unpack(uploads[0]))
        if len(uploads) > MAX_FILES:
            raise ValidationError("Upload up to 100 covers or PDFs at once.")
        grouped = [[("PDF" if f.name.lower().endswith(".pdf") else "cover", f)] for f in uploads]
    else:
        refs = [(k, request.FILES[k]) for k in PHOTO_KINDS if k in request.FILES]
        if refs:
            grouped = [refs]
    if not grouped:
        raise ValidationError("Choose photos, a PDF or a populated folder first.")
    if mode != "drive":
        for group in grouped:
            for kind, file in group:
                validate_upload(file, kind)
    with ExitStack() as stack:
        staged = {}
        if mode != "drive":
            for group in grouped:
                for _, file in group:
                    staged[id(file)] = stack.enter_context(stage_upload(file))
        return persist(request, token, mode, lang, grouped, staged)


def persist(request, token, mode, lang, grouped, staged):
    written = []
    try:
        with transaction.atomic():
            Profile.objects.filter(user=request.user).update(storage_used=F("storage_used"))
            if mode == "book":
                prior = Entry.objects.filter(uuid=token, owner=request.user).first()
                if prior:
                    return prior
                batch = None
            else:
                batch, new = Batch.objects.get_or_create(
                    uuid=token,
                    owner=request.user,
                    kind="scan",
                    defaults={
                        "name": f"Scan · {len(grouped)} files",
                        "state": "running",
                    },
                )
                if not new:
                    return batch
            for group in grouped:
                name = group[0][1].display_name if mode == "drive" else group[0][1].name
                entry = Entry.objects.create(
                    owner=request.user,
                    state="queued",
                    batch=batch,
                    language=lang,
                    mode="catalogue" if batch else "count",
                    data={"source_name": name[:240]},
                    **({"uuid": token} if not batch else {}),
                )
                for kind, file in group:
                    asset = Asset(entry=entry, kind=kind, size=file.size)
                    if mode == "drive":
                        if not can_edit(request.user, file):
                            raise PermissionDenied
                        asset.name = file.display_name
                        asset.drive_file = file
                        asset.checksum = file.checksum
                    else:
                        asset.name = file.name[:255]
                        storage_key, partial, asset.checksum = staged[id(file)]
                    if (
                        kind == "PDF"
                        and Asset.objects.filter(
                            kind="PDF",
                            checksum=asset.checksum,
                            entry__owner=request.user,
                        )
                        .exclude(entry__state__in=["failed", "skipped"])
                        .exists()
                    ):
                        entry.state = "skipped"
                        entry.message = "This PDF is already in your inventory or scan queue."
                        entry.save()
                        break
                    if mode != "drive":
                        _, asset.storage_path, asset.checksum = save_file(
                            file,
                            request.user,
                            storage_token=storage_key,
                            staged=(partial, asset.checksum),
                        )
                        written.append(asset)
                    asset.save()
            if batch and not batch.entries.filter(state="queued").exists():
                batch.state = "done"
                batch.save()
            return batch or entry
    except Exception:
        for a in written:
            physical_delete(a)
        raise
