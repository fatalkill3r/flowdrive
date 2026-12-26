import re

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.adminpanel.models import SystemSettings
from apps.files.models import Folder
from apps.sharing.services.public_links import LINK_EXPIRY_DAYS

from . import youtube_channels as youtube
from .access import LANGUAGES
from .channel_automation import INTERVAL, RETRY_MINUTES, retry_upload
from .models import ChannelAutomation, ChannelUpload
from .styles import looks

SALT = "reels.confirm-channel"
LABELS = {
    "detected": "Checking recording",
    "processing": "Creating reels",
    "retrying": "Waiting to retry download",
    "skipped": "Skipped",
    "review": "Ready for your review",
    "publishing": "Creating links",
    "emailing": "Sending email",
    "sent": "Sent to mail relay",
    "failed": "Needs attention",
}


class OptionsForm(forms.Form):
    template = forms.ChoiceField(label="Reel template")
    count = forms.IntegerField(
        label="Maximum reels per upload", min_value=1, max_value=10, initial=3
    )
    language = forms.ChoiceField(choices=LANGUAGES.items(), initial="auto")
    topic = forms.CharField(label="Topic (optional)", required=False, max_length=500)
    destination = forms.ModelChoiceField(
        queryset=Folder.objects.none(),
        required=False,
        empty_label="Shared Reels / channel / recording (automatic)",
    )
    recipients = forms.CharField(
        label="Email recipients",
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text="Separate addresses with commas or new lines. Each person receives a separate email.",
    )
    mode = forms.ChoiceField(
        label="Delivery",
        choices=[
            ("automatic", "Send automatically"),
            ("review", "Review before sending"),
        ],
    )
    expiry = forms.ChoiceField(label="Links expire after", initial="7d")
    downloads = forms.BooleanField(
        label="Allow recipients to download the MP4s", required=False
    )

    def __init__(self, user, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.catalog = {entry["key"]: entry for entry in looks(user)}
        self.fields["template"].choices = [
            (k, t["name"]) for k, t in self.catalog.items()
        ]
        self.fields["destination"].queryset = (
            Folder.objects.active().filter(owner=user).order_by("name")
        )
        rules = SystemSettings.load()
        self.fields["expiry"].choices = [
            (key, f"{d} days" if d > 1 else "1 day")
            for key, d in LINK_EXPIRY_DAYS.items()
            if d <= rules.max_public_link_days
        ]

    def clean_recipients(self):
        addresses = {}
        for address in re.split(r"[,;\n]", self.cleaned_data["recipients"]):
            address = address.strip()
            if address:
                validate_email(address)
                addresses.setdefault(address.casefold(), address)
        if not 1 <= len(addresses) <= 25:
            raise ValidationError("Enter 1 to 25 recipient addresses.")
        return list(addresses.values())

    def options(self):
        d = self.cleaned_data
        return {
            "template": self.catalog[d["template"]],
            "count": d["count"],
            "language": d["language"],
            "topic": d["topic"],
            "recipients": d["recipients"],
            "review": d["mode"] == "review",
            "expiry": d["expiry"],
            "downloads": d["downloads"],
            "auto_folder": d["destination"] is None,
        }


@login_required
def monitors(request):
    return render(
        request,
        "reels/channels.html",
        {
            "monitors": ChannelAutomation.objects.filter(owner=request.user).order_by(
                "name"
            )
        },
    )


@login_required
def configure_monitor(request, pk=None):
    monitor = (
        get_object_or_404(ChannelAutomation, pk=pk, owner=request.user) if pk else None
    )
    channel = None
    proof = request.POST.get("proof", "")
    value = request.POST.get("channel", "").strip()
    error = ""
    if monitor:
        o = monitor.options
        initial = {
            **o,
            "template": o["template"]["key"],
            "destination": monitor.destination_id,
            "recipients": ", ".join(o["recipients"]),
            "mode": "review" if o["review"] else "automatic",
        }
    else:
        initial = {"recipients": request.user.profile.reel_delivery_email}
    form = OptionsForm(
        request.user,
        request.POST
        if request.method == "POST" and request.POST.get("action") == "save"
        else None,
        initial=initial,
    )
    if request.method == "POST":
        try:
            if not monitor:
                if request.POST.get("action") == "lookup":
                    channel_id, name, rows = youtube.resolve(value)
                    channel = {
                        "id": channel_id,
                        "name": name,
                        "latest": rows[0][1] if rows else "",
                        "owner": request.user.pk,
                    }
                    proof = signing.dumps(channel, salt=SALT)
                else:
                    channel = signing.loads(proof, salt=SALT, max_age=3600)
                    if channel["owner"] != request.user.pk:
                        raise signing.BadSignature
            if request.POST.get("action") == "save" and form.is_valid():
                options = form.options()
                folder = form.cleaned_data["destination"]
                if monitor:
                    ChannelAutomation.objects.filter(pk=monitor.pk).update(
                        options=options, destination=folder
                    )
                else:
                    start = timezone.now()
                    name, rows = youtube.channel_head(channel["id"])
                    with transaction.atomic():
                        monitor = ChannelAutomation.objects.create(
                            owner=request.user,
                            channel_id=channel["id"],
                            name=name[:200],
                            options=options,
                            destination=folder,
                            anchors=[r[0] for r in rows],
                            last_checked=start,
                            next_check=start + INTERVAL,
                        )
                return redirect("reels:channel_detail", pk=monitor.pk)
        except signing.BadSignature:
            error = "Look up the channel again to confirm it."
            channel = None
        except IntegrityError:
            error = "You already monitor this channel."
        except (ValueError, OSError, SyntaxError, KeyError) as exc:
            error = str(exc)[:350]
    return render(
        request,
        "reels/channel_form.html",
        {
            "monitor": monitor,
            "channel": channel,
            "proof": proof,
            "value": value,
            "form": form,
            "error": error,
        },
    )


@login_required
def channel_detail(request, pk):
    monitor = get_object_or_404(ChannelAutomation, pk=pk, owner=request.user)
    rows = Paginator(
        monitor.uploads.select_related("job")
        .prefetch_related("deliveries")
        .order_by("-created"),
        20,
    ).get_page(request.GET.get("page"))
    for row in rows:
        row.label = (
            row.job.get_state_display()
            if row.state == "processing" and row.job_id
            else LABELS.get(row.state, row.state)
        )
        row.uncertain = any(d.state == "uncertain" for d in row.deliveries.all())
    return render(
        request, "reels/channel_detail.html", {"monitor": monitor, "uploads": rows, "retry_limit": len(RETRY_MINUTES)}
    )


@login_required
@require_POST
def channel_action(request, pk):
    monitor = get_object_or_404(ChannelAutomation, pk=pk, owner=request.user)
    action = request.POST.get("action")
    if action in ("pause", "resume"):
        ChannelAutomation.objects.filter(pk=pk).update(
            enabled=action == "resume", next_check=timezone.now()
        )
    elif action in ("release", "retry"):
        upload = get_object_or_404(
            ChannelUpload, monitor=monitor, pk=request.POST.get("upload")
        )
        if action == "release" and monitor.enabled:
            ChannelUpload.objects.filter(pk=upload.pk, state="review").update(
                state="publishing", next_attempt=timezone.now()
            )
        elif action == "retry" and monitor.enabled:
            try:
                retry_upload(upload, confirm=request.POST.get("confirmed") == "on")
            except (ValueError, ValidationError) as exc:
                from django.contrib import messages

                messages.error(request, str(exc))
    return redirect("reels:channel_detail", pk=pk)
