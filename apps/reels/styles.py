import json
import uuid
from io import BytesIO

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from PIL import Image

from apps.files.models import File
from apps.files.services.storage import open_file, usage_summary

from .access import default_destination, eligible, writable
from .design import (
    INSTRUMENTS,
    FILTER_NAMES,
    MATRICES,
    STARTERS,
    SERIES,
    TRACKS,
    SILENT_BED,
    artwork,
    builtin_entry,
    layout,
    matrix,
    validate_design,
)
from .workspaces import destination_scope, visible_jobs
from .media import stream_video
from .models import ReelClip, ReelJob, ReelTemplate


def get_clip(item):
    clip = getattr(item, "reel_clip", None)
    return clip if clip and str(clip.output_key) == item.stored_name else None


def sources(user, value):
    item = get_object_or_404(File.objects.active().select_related("folder", "reel_clip__job"), uuid=value)
    clip = get_clip(item)
    if not clip or clip.job.manual_format or not eligible(user, item):
        raise Http404
    base = item
    base_clip = clip
    seen = {item.pk}
    while base_clip.job.style_snapshot:
        prior = base_clip.job.source
        if (
            not prior
            or prior.pk in seen
            or prior.checksum != base_clip.job.source_checksum
            or not eligible(user, prior)
            or (prior.owner_id != user.pk and not writable(user, prior, item.folder))
        ):
            break
        prior_clip = get_clip(prior)
        if not prior_clip:
            break
        seen.add(prior.pk)
        base, base_clip = prior, prior_clip
    return item, clip, base


STARTING_LOOKS = [builtin_entry(key) for key in SERIES] + [
    {"key": f"starter-{i}", "name": name, "design": design}
    for i, (name, design) in enumerate(STARTERS.items())
]


def selected_look(catalog, key):
    for entry in catalog:
        if entry["key"] == key:
            return entry
    raise ValidationError("Choose one of your available templates.")


def clip_look(clip):
    return clip.template_snapshot or clip.job.template_snapshot or builtin_entry(clip.job.preset)


def source_has_bed(clip):
    if clip.job.style_snapshot:
        # Prior copies can already contain mixed audio, even when their template has no sound settings.
        return True
    sound = clip.sound_override or clip_look(clip)["design"].get("sound", SILENT_BED)
    return sound["track"] != "off" and sound["level"] > 0


def original_for(user, item, base):
    clip = get_clip(base)
    if not clip or clip.job.style_snapshot:
        return None
    job = clip.job
    if job.youtube_id:
        return clip if job.media_digest and visible_jobs(user).filter(pk=job.pk).exists() else None
    if (
        eligible(user, job.source)
        and job.source.checksum == job.source_checksum
        and (
            writable(user, job.source, item.folder)
            or (item.folder_id is None and item.owner_id == user.pk and job.source.owner_id == user.pk)
        )
    ):
        return clip
    return None


def editable_copy(user, item, clip, original, selected, token, *, keep_current):
    # Reuse the original cut list and dry recording so changing music actually replaces the old bed.
    try:
        token = uuid.UUID(token)
        if token.version != 4:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Reload this reel and try again.")
    with transaction.atomic():
        ReelJob.objects.filter(uuid=token, creator=user).update(uuid=token)
        folder = item.folder or (
            default_destination(user, item, clip.title) if item.owner_id == user.pk else None
        )
        if not writable(user, item, folder) or not original_for(user, item, original.output):
            raise ValidationError("Access to the original recording has changed.")
        prior = original.job
        job, created = ReelJob.objects.get_or_create(
            uuid=token,
            defaults=dict(
                creator=user,
                source=prior.source,
                source_checksum=prior.source_checksum,
                youtube_id=prior.youtube_id,
                media_digest=prior.media_digest,
                destination=folder,
                workspace=destination_scope(None, user, prior.source, folder),
                duration=prior.duration,
                requested=1,
                draft_at=timezone.now(),
                title=clip.title,
                language=prior.language,
                template_snapshot=selected,
                preset="weekly" if layout(selected["design"]) == "framed" else "plain",
            ),
        )
        if job.creator_id != user.pk:
            raise ValidationError("Reload this reel and try again.")
        if created:
            keep_sound = None
            if keep_current:
                default_sound = selected["design"].get("sound", SILENT_BED)
                original_sound = original.sound_override or clip_look(original)["design"].get(
                    "sound", SILENT_BED
                )
                effective = clip.job.style_snapshot.get("sound") or original_sound
                if effective["track"] == "rotate" and original.number != 1:
                    effective = {
                        **effective,
                        "track": INSTRUMENTS[(original.number - 1) % len(INSTRUMENTS)],
                    }
                if effective != default_sound or original.sound_override:
                    keep_sound = effective
            ReelClip.objects.create(
                job=job,
                number=1,
                title=clip.title,
                start=original.start,
                end=original.end,
                ranges=original.kept,
                effects=original.effects,
                exposure=original.exposure,
                center=original.center,
                cover=clip.cover,
                sound_override=keep_sound,
                excerpt=original.excerpt,
            )
        return job


def looks(user):
    return STARTING_LOOKS + [
        {"key": str(t.uuid), "name": t.name, "design": t.design}
        for t in ReelTemplate.objects.filter(owner=user)
    ]


@login_required
def library(request):
    return render(
        request,
        "reels/template_library.html",
        {
            "templates": ReelTemplate.objects.filter(owner=request.user),
            "starters": STARTING_LOOKS,
            "stats": usage_summary(request.user),
        },
    )


def queue_copy(user, item, clip, base, name, design, token):
    from .effects import cover_time

    try:
        token = uuid.UUID(token)
        if token.version != 4:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Reload the editor and try saving again.")
    with transaction.atomic():
        # Handle repeated submissions without rendering a second copy.
        ReelJob.objects.filter(uuid=token, creator=user).update(uuid=token)
        prior = ReelJob.objects.filter(uuid=token, creator=user).first()
        if prior:
            return prior
        folder = item.folder
        if folder is None and item.owner_id == user.pk:
            folder = default_destination(user, item, clip.title)
        if not writable(user, item, folder) or not writable(user, base, folder):
            raise ValueError("You need edit access to the reel and its destination folder.")
        base_clip = get_clip(base)
        duration = base_clip.finished_runtime
        input_layout = (
            "classic"
            if layout(clip_look(base_clip)["design"]) == "framed" and not base_clip.job.style_snapshot
            else "full"
        )
        job, created = ReelJob.objects.get_or_create(
            uuid=token,
            defaults={
                "creator": user,
                "source": base,
                "source_checksum": base.checksum,
                "title": clip.title,
                "destination": folder,
                "workspace": destination_scope(None, user, base, folder),
                "duration": duration,
                "requested": 1,
                "state": ReelJob.State.APPROVED,
                "style_snapshot": {
                    "name": name,
                    "design": design,
                    "layout": input_layout,
                    **(
                        {"sound": design["sound"]}
                        if "sound" in design and not source_has_bed(base_clip)
                        else {}
                    ),
                },
            },
        )
        if job.creator_id != user.pk:
            raise ValueError("Reload the editor and try saving again.")
        if created:
            ReelClip.objects.create(
                job=job, number=1, title=clip.title, start=0, end=duration, cover=min(cover_time(duration,clip.effects,clip.cover),max(0,duration-.04)), effects={}
            )
        return job


@login_required
def editor(request, template_id=None, file_id=None):
    user = request.user
    template = get_object_or_404(ReelTemplate, uuid=template_id, owner=user) if template_id else None
    item, clip, base = sources(user, file_id) if file_id else (None, None, None)
    catalog = looks(user)
    original = original_for(user, item, base) if item else None
    if (
        original
        and request.GET.get("finished") != "1"
        and (request.method == "GET" or request.POST.get("action") == "reopen")
    ):
        current = (
            {
                "key": "current",
                "name": clip.job.style_snapshot["name"],
                "design": clip.job.style_snapshot["design"],
            }
            if clip.job.style_snapshot
            else clip_look(clip)
        )
        error = ""
        if request.method == "POST":
            try:
                key = request.POST.get("template", "current")
                selected = current if key == "current" else selected_look(catalog, key)
                job = editable_copy(
                    user,
                    item,
                    clip,
                    original,
                    selected,
                    request.POST.get("submission"),
                    keep_current=key == "current",
                )
                return redirect("reels:detail", job.uuid)
            except ValidationError as exc:
                error = " ".join(exc.messages)
        return render(
            request,
            "reels/reopen.html",
            dict(
                item=item,
                clip=clip,
                current=current,
                catalog=catalog,
                submission=uuid.uuid4(),
                error=error,
                stats=usage_summary(user),
            ),
            status=400 if error else 200,
        )
    preferred = request.GET.get("look", "")
    look = next((entry for entry in catalog if entry["key"] == preferred), catalog[0])
    if template:
        look = {"name": template.name, "key": str(template.uuid), "design": template.design}
    elif clip and not clip.job.style_snapshot and not preferred:
        look = {**clip_look(clip), "key": ""}
    elif clip and clip.job.style_snapshot and not preferred:
        look = {**clip.job.style_snapshot, "key": ""}
    name = look["name"] if (template or item or preferred) else ""
    design = look["design"]
    error = ""
    if request.method == "POST":
        try:
            design = validate_design(json.loads(request.POST.get("design", "")))
            name = request.POST.get("name", "").strip()
            if not 1 <= len(name) <= 80:
                raise ValueError("Give the template a name of up to 80 characters.")
            action = request.POST.get("action")
            if action == "render" and item:
                job = queue_copy(user, item, clip, base, name, design, request.POST.get("submission"))
                return redirect("reels:detail", job.uuid)
            if action != "save":
                raise ValueError("Choose a template action.")
            with transaction.atomic():
                record = template or ReelTemplate(owner=user)
                record.name, record.design = name, design
                record.save()
            messages.success(request, "Template saved.")
            if item:
                return redirect(
                    reverse("reels:style_reel", args=[item.uuid]) + "?finished=1&look=" + str(record.uuid)
                )
            return redirect("reels:templates")
        except ValidationError as exc:
            error = " ".join(exc.messages)
        except IntegrityError:
            error = "You already have a template with this name. Choose another name or edit it in My templates."
        except (ValueError, TypeError) as exc:
            error = str(exc) or "Check the template settings."
    base_clip = get_clip(base) if base else None
    return render(
        request,
        "reels/template_editor.html",
        {
            "item": item,
            "clip": clip,
            "template": template,
            "name": name,
            "catalog": catalog,
            "key": look["key"],
            "design": design,
            "tracks": TRACKS,
            "mixed_audio": bool(base_clip and source_has_bed(base_clip)),
            "filters": FILTER_NAMES,
            "matrices": MATRICES,
            "submission": uuid.uuid4(),
            "classic": base_clip
            and layout(clip_look(base_clip)["design"]) == "framed"
            and not base_clip.job.style_snapshot,
            "flattened": base_clip
            and (
                bool(base_clip.job.style_snapshot)
                or (
                    clip_look(base_clip)["design"]["filter"] != "natural"
                    and clip_look(base_clip)["design"]["strength"] > 0
                )
                or any(
                    clip_look(base_clip)["design"][k]["opacity"]
                    or clip_look(base_clip)["design"][k]["text"]
                    for k in ("top", "bottom")
                )
            ),
            "sides": [("top", "Top"), ("bottom", "Bottom")],
            "error": error,
            "stats": usage_summary(user),
        },
        status=400 if error else 200,
    )


@login_required
@require_POST
def graphic(request):
    try:
        design = validate_design(json.loads(request.POST.get("design", "")))
        title = request.POST.get("title", "")[:100]
        out = BytesIO()
        artwork(design, title).resize((378, 672), resample=3).save(out, format="PNG")
    except (ValueError, TypeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return HttpResponse(
        out.getvalue(), content_type="image/png", headers={"Cache-Control": "private, no-store"}
    )


@login_required
def media(request, file_id):
    _, _, base = sources(request.user, file_id)
    return stream_video(request, open_file(base))


@login_required
def thumbnail(request, key):
    if key in SERIES or key.startswith("starter-"):
        look = next((entry for entry in STARTING_LOOKS if entry["key"] == key), None)
        if not look:
            raise Http404
        design = look["design"]
    else:
        try:
            value = uuid.UUID(key)
        except ValueError:
            raise Http404
        design = get_object_or_404(ReelTemplate, uuid=value, owner=request.user).design
    with Image.open(settings.BASE_DIR / "static/img/reel-template-sample.jpg") as photo:
        canvas = photo.convert("RGB").resize((180, 320), Image.Resampling.LANCZOS)
    coeff = matrix(design)
    colors = [x for i in range(0, 9, 3) for x in [*coeff[i : i + 3], 0]]
    canvas = canvas.convert("RGB", colors).convert("RGBA")
    canvas.alpha_composite(artwork(design, "जीव किसे कहते हैं?").resize(canvas.size, Image.Resampling.LANCZOS))
    out = BytesIO()
    canvas.convert("RGB").save(out, format="JPEG", quality=82)
    return HttpResponse(
        out.getvalue(), content_type="image/jpeg", headers={"Cache-Control": "private, no-cache"}
    )


@login_required
@require_POST
def remove(request, template_id):
    template = get_object_or_404(ReelTemplate, uuid=template_id, owner=request.user)
    template.delete()
    messages.success(request, "Template deleted.")
    return redirect("reels:templates")
