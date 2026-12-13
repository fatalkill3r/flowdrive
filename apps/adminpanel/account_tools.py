import mimetypes
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .credential_delivery import deliver, temporary_password, validate_delivery
from apps.audit.models import AuditEvent
from apps.audit.services.audit import record
from apps.files.models import File, Folder
from apps.files.services.preview import (
    preview_kind,
    text_content,
    document_content,
    spreadsheet_sheets,
    PreviewError,
)
from apps.files.services.storage import open_file
from apps.files.services.thumbnails import open_thumbnail
from apps.reels.media import stream_video


def system_admin(user):
    return user.is_active and (user.is_superuser or user.groups.filter(name="System Admin").exists())


def may_reset(actor, target):
    if actor.pk == target.pk or not actor.has_perm("adminpanel.manage_users"):
        return False
    if actor.is_superuser:
        return True
    if target.is_superuser or target.is_staff or target.groups.filter(name="System Admin").exists():
        return False
    return system_admin(actor) or not (
        target.groups.exclude(name__in=["Member", "Reel Studio"]).exists() or target.user_permissions.exists()
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def reset(request, user_id):
    target = get_object_or_404(get_user_model(), pk=user_id)
    if not may_reset(request.user, target):
        raise PermissionDenied
    temporary = None
    if request.method == "POST":
        with transaction.atomic():
            get_user_model().objects.filter(pk=target.pk).update(password=F("password"))
            target = get_user_model().objects.get(pk=target.pk)
            if not may_reset(request.user, target):
                raise PermissionDenied
            temporary = temporary_password()
            method = request.POST.get("delivery", "manual")
            try:
                validate_delivery(method, target.username, target.email, temporary)
            except ValueError as exc:
                return render(request, "adminpanel/reset.html", {"account": target, "delivery_error": str(exc)}, status=400)
            target.set_password(temporary)
            target.save(update_fields=["password"])
            target.profile.must_change_password = True
            target.profile.save(update_fields=["must_change_password"])
            record("ADMIN_PASSWORD_RESET", request.user, target_user=target, metadata={"delivery": method})
        return deliver(request, target, temporary, method)
    return render(request, "adminpanel/reset.html", {"account": target, "temporary": temporary})


def owner_for(request, user_id):
    if not system_admin(request.user):
        raise PermissionDenied
    return get_object_or_404(get_user_model(), pk=user_id)


def check_tree(folder, owner):
    while folder:
        if folder.is_deleted or folder.owner_id != owner.pk:
            raise Http404
        folder = folder.parent


@login_required
@never_cache
@require_safe
def browse(request, user_id, folder_id=None):
    owner = owner_for(request, user_id)
    folder = get_object_or_404(Folder.objects.active(), uuid=folder_id, owner=owner) if folder_id else None
    check_tree(folder, owner)
    record("ADMIN_FILES_BROWSED", request.user, folder, target_user=owner)
    per_page = (
        int(request.GET.get("per_page")) if request.GET.get("per_page") in ("25", "50", "100") else 50
    )
    return render(
        request,
        "adminpanel/browse.html",
        {
            "account": owner,
            "folder": folder,
            "per_page": per_page,
            "folders": Folder.objects.active().filter(owner=owner, parent=folder),
            "page": Paginator(File.objects.active().filter(owner=owner, folder=folder), per_page).get_page(
                request.GET.get("page")
            ),
        },
    )


@login_required
@never_cache
@require_safe
def item(request, user_id, file_id, action):
    owner = owner_for(request, user_id)
    file = get_object_or_404(File.objects.active(), uuid=file_id, owner=owner)
    check_tree(file.folder, owner)
    if action not in ("preview", "content", "download", "thumbnail"):
        raise Http404
    event = "ADMIN_FILE_" + action.upper()
    if not AuditEvent.objects.filter(
        actor=request.user,
        target_user=owner,
        object_uuid=file.uuid,
        event_type=event,
        created_at__gte=timezone.now() - timedelta(minutes=2),
    ).exists():
        record(event, request.user, file, target_user=owner)
    kind = preview_kind(file)
    if action == "preview":
        content = sheets = None
        try:
            if kind in ("text", "csv", "json"):
                content = text_content(file)
            elif kind == "document":
                content = document_content(file)
            elif kind == "spreadsheet":
                sheets = spreadsheet_sheets(file)
        except PreviewError as error:
            content = str(error)
        return render(
            request,
            "adminpanel/file_preview.html",
            {"account": owner, "file": file, "kind": kind, "content": content, "sheets": sheets},
        )
    if action == "thumbnail":
        if not file.has_thumbnail:
            raise Http404
        stream, mime = open_thumbnail(file)
        response = FileResponse(
            stream,
            content_type=mime
            if mime in ("image/jpeg", "image/png", "image/webp", "image/gif")
            else "application/octet-stream",
        )
    else:
        if action == "content" and kind not in ("image", "video", "audio", "pdf"):
            raise Http404
        mime = mimetypes.guess_type(file.display_name)[0] or "application/octet-stream"
        response = stream_video(request, open_file(file))
        inline = mime.split("/")[0] in ("video", "audio", "image") or mime == "application/pdf"
        response["Content-Type"] = mime if action == "content" and inline else "application/octet-stream"
        response["Content-Disposition"] = content_disposition_header(
            action == "download", file.display_name
        )
    response["Content-Security-Policy"] = "sandbox"
    response["X-Content-Type-Options"] = "nosniff"
    return response
