import io
import uuid
import zipfile
from datetime import timedelta
from functools import wraps
from urllib.parse import urlencode

import qrcode
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Prefetch, Sum
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from apps.audit.services.audit import record
from apps.files.models import File, Folder
from apps.files.services.storage import StorageError, usage_summary
from apps.sharing.services.permissions import can_download, can_preview

from . import assets, grouping, sheets
from . import catalogue as cat
from .models import Asset, Batch, Edition, Entry, Holding, Movement, Work
from .recognition import PHOTO_KINDS, image_of, jpeg


def access(perm="view_work"):
    def decorate(fn):
        @login_required
        @never_cache
        @wraps(fn)
        def check(request, *args, **kwargs):
            if not request.user.has_perms(["granth.view_work", "granth." + perm]):
                raise PermissionDenied
            return fn(request, *args, **kwargs)

        return check

    return decorate


def may(user, code):
    return user.has_perm("granth." + code + "_granth")


def show(r, template, tab, **context):
    return render(
        r, "granth/" + template + ".html", dict(tab=tab, stats=usage_summary(r.user), **context)
    )


def page(r, qs, limit=24):
    return Paginator(qs, limit).get_page(r.GET.get("page"))


def clean_filters(data):
    return {
        k: data[k][: 3000 if k == "ids" else 250].strip()
        for k in sheets.FILTERS
        if data.get(k, "").strip()
    }


def fail(r, exc):
    text = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
    messages.error(r, text)


def token(r):
    try:
        return uuid.UUID(r.POST.get("token", ""))
    except ValueError:
        raise ValidationError("Reload this page before submitting.") from None


def shelf_options():
    return Holding.objects.order_by("location").values_list("location", flat=True).distinct()


def choices(model, key):
    return model.objects.exclude(**{key: ""}).order_by(key).values_list(key, flat=True).distinct()[:500]


def covers():
    return Prefetch(
        "entries",
        Entry.objects.filter(assets__isnull=False).distinct().prefetch_related("assets"),
        to_attr="sources",
    )


def totals(holding):
    d = holding.aggregate(**{k: Sum(k, default=0) for k in cat.NUM})
    d["available"] = d["quantity"] - sum(d[k] for k in cat.NUM[1:])
    return d


@access()
def index(r):
    f = clean_filters(r.GET)
    qs = sheets.catalogue(f)
    stock = Holding.objects.filter(edition__in=qs)
    if f.get("location"):
        stock = stock.filter(key=cat.norm(f["location"]))
    stats = totals(stock)
    stats.update(
        titles=qs.values("work_id").order_by().distinct().count(),
        pdf=qs.filter(has_pdf=True).count(),
    )
    items = page(r, qs.prefetch_related("holdings", covers()))
    for ed in items:
        pictures = [a for e in ed.sources for a in e.assets.all() if not a.is_pdf]
        ed.cover = min(pictures, key=lambda a: a.kind != "cover", default=None)
        ed.copies = sum(
            h.quantity
            for h in ed.holdings.all()
            if not f.get("location") or h.key == cat.norm(f["location"])
        )
    options = [
        ("author", "Author", choices(Work, "author")),
        ("publisher", "Publisher", choices(Edition, "publisher")),
        ("language", "Language", choices(Edition, "language")),
        ("category", "Category", choices(Work, "category")),
        ("location", "Location", shelf_options()),
        (
            "format",
            "Format",
            [("digital", "Has PDF"), ("physical", "Has physical copies")],
        ),
    ]
    filters = [(k, label, vals, f.get(k, "")) for k, label, vals in options]
    return show(
        r,
        "index",
        "catalogue",
        items=items,
        metrics=stats,
        filters=filters,
        f=f,
        params=urlencode(f),
        has_filters=bool(set(f) - {"q"}),
    )


@access("record_granth")
def capture(r, bulk=False):
    if bulk and not may(r.user, "review"):
        raise PermissionDenied
    if r.method == "POST":
        try:
            job = assets.queue_files(r, token(r))
            return redirect("granth:batch" if isinstance(job, Batch) else "granth:entry", job.uuid)
        except (ValidationError, StorageError) as ex:
            fail(r, ex)
        except OSError:
            messages.error(r, "Could not store the upload. Check storage availability and try again.")
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, Folder.DoesNotExist):
            messages.error(r, "Check that the folder exists or the ZIP is readable and has no password.")
    context = {}
    if bulk:
        context["folders"] = (
            Folder.objects.active().filter(owner=r.user).select_related("parent").order_by("name")
        )
        context["pdfs"] = (
            File.objects.active().filter(owner=r.user, extension__iexact="pdf").order_by("display_name")
        )
    return show(
        r,
        "capture",
        "batch" if bulk else "capture",
        bulk=bulk,
        token=uuid.uuid4(),
        photos=PHOTO_KINDS.items(),
        languages=cat.LANGS.items(),
        **context,
    )


def entries(user):
    base = Entry.objects.select_related("owner", "edition__work")
    return base if may(user, "review") else base.filter(owner=user)


@access("record_granth")
def queue(r):
    state = r.GET.get("state", "open")
    qs = entries(r.user)
    if state == "open":
        qs = qs.exclude(state__in=["approved", "skipped", "grouped"])
    elif state != "all":
        qs = qs.filter(state=state)
    if r.GET.get("mine"):
        qs = qs.filter(owner=r.user)
    return show(
        r,
        "queue",
        "queue",
        items=page(r, qs.select_related("batch", "photo_member")),
        states=Entry.STATES,
        state=state,
        params=urlencode({"state": state, "mine": r.GET.get("mine", "")}),
    )


def wrap_group_details(form):
    # Keep long titles and multiple contributor credits readable on narrow screens.
    for key in ("title", "author", "publisher", "commentator", "editor", "translator", "series"):
        text = form[key].value() or ""
        if len(text) > 25 or key == "commentator":
            field = form.fields[key]
            field.widget = forms.Textarea(
                attrs={**field.widget.attrs, "rows": min(8, 2 + len(text) // 30)}
            )


def fields(form):
    main = [
        "title",
        "author",
        "publisher",
        "language",
        "category",
        "edition",
        "year",
        "volume",
        "isbn",
        "aliases",
        "tags",
    ]
    return {
        "main": [form[k] for k in main],
        "more": [form[k] for k in cat.EXTRA],
        "categories": cat.CATEGORIES,
        "languages": list(cat.LANGS.values())[:-1],
    }


def can_sign(u, mode):
    return may(u, "manage" if mode != "catalogue" else "review")


@transaction.atomic
def decide(r, e, action, form):
    try:
        revision = int(r.POST["revision"])
    except (KeyError, ValueError):
        raise ValidationError("Reload before submitting.") from None
    e = cat.claim(e.pk, revision, ["ready", "failed", "returned", "pending"])
    reviewer = may(r.user, "review")
    if not reviewer and (e.owner_id != r.user.pk or e.state == "pending"):
        raise PermissionDenied
    if action == "retry" and e.state == "failed" and e.assets.exists():
        e.state = "queued"
        e.message = ""
        if e.batch_id:
            Batch.objects.filter(pk=e.batch_id).update(state="running")
    elif action == "skip":
        if hasattr(e, "photo_member"):
            raise ValidationError("Ungroup the photos before skipping individual drafts.")
        e.state = "skipped"
        e.message = "Skipped during review."
    elif action == "return" and reviewer and e.state == "pending":
        e.message = r.POST.get("reason", "").strip()[:500]
        if not e.message:
            raise ValidationError("Describe what needs correction.")
        e.state = "returned"
    elif action == "revise" and reviewer and e.state == "pending":
        e.state = "ready"
        e.message = "Check the details and submit again."
    elif action == "draft" and e.state != "pending":
        data = {}
        for key, field in form.fields.items():
            data[key] = field.clean(r.POST.get(key))
        e.mode = data["mode"]
        e.data = data
        e.state = "ready"
        e.message = ""
        messages.success(r, "Draft saved in the review queue.")
    elif action == "submit" and e.state != "pending":
        d = form.cleaned_data
        e.baseline = cat.snapshot(d)
        if e.baseline["edition"] and not d["match"]:
            raise ValidationError(
                f"That edition already exists. Choose E-{e.baseline['edition']:06} below to use it."
            )
        if d["mode"] in ("issue", "transfer") and d["quantity"] > e.baseline["location"][2]:
            raise ValidationError("There are not enough available copies at this location.")
        e.data = d
        e.mode = d["mode"]
        e.state = "pending"
        e.message = ""
        if d["location"]:
            r.session["granth_shelf"] = d["location"]
    elif action in ("approve", "next") and e.state == "pending" and can_sign(r.user, e.mode):
        if cat.snapshot(e.data) != e.baseline:
            raise ValidationError(
                "This edition or shelf has changed. Choose Edit details and review the updated quantities."
            )
        cat.approve(e, r.user)
        messages.success(r, "Approved and saved to the catalogue.")
        if action == "next":
            if e.batch_id:
                following = e.batch.entries.filter(state="ready").order_by("pk").first()
                if following:
                    return redirect("granth:entry", following.uuid)
                if e.batch.owner_id == r.user.pk:
                    return redirect("granth:batch", e.batch.uuid)
                return redirect("granth:queue")
            return redirect("granth:capture")
        return redirect("granth:detail", e.edition_id)
    else:
        raise PermissionDenied
    e.save()
    cat.history(e, r.user, action, e.data if action == "submit" else {"message": e.message})
    if action in ("draft", "skip"):
        return redirect("granth:queue")
    if action == "submit" and not can_sign(r.user, e.mode):
        messages.success(r, "Sent for review. You can record the next book.")
        return redirect("granth:queue")
    return redirect("granth:entry", e.uuid)


@access("record_granth")
def entry(r, key):
    e = get_object_or_404(entries(r.user), uuid=key)
    reviewer = may(r.user, "review")
    if e.state == "grouped":
        return redirect("granth:entry", e.photo_member.combined.uuid)
    if e.state == "approved":
        return redirect("granth:detail", e.edition_id)
    refs = list(e.assets.select_related("drive_file"))
    for a in refs:
        if not a.storage_path and (not a.drive_file or not can_preview(r.user, a.drive_file)):
            a.text = ""
    editable = e.state in ("ready", "returned", "failed")
    initial = {"mode": e.mode, "location": r.session.get("granth_shelf", ""), **e.data}
    action = r.POST.get("action")
    form = cat.CatalogueForm(r.POST if action in ("submit", "draft") else None, initial=initial)
    if r.method == "POST":
        try:
            if action != "submit" or form.is_valid():
                return decide(r, e, action, form)
        except ValidationError as ex:
            fail(r, ex)
    data = form.data if form.is_bound else initial
    match = (
        cat.matches(data, next((a.fingerprint for a in refs if a.fingerprint), ""))
        if editable
        else []
    )
    photo_context = {}
    if reviewer and e.batch_id and e.batch.kind == "scan" and editable:
        if hasattr(e, "photo_member"):
            photo_context["combined"] = True
            wrap_group_details(form)
            refs.sort(key=lambda a: a.kind != "cover")
        elif e.batch.state in grouping.CLOSED_BATCH:
            group_photos = grouping.available(e.batch)
            if any(p.pk == e.pk for p in group_photos):
                photo_context["can_group"] = len(group_photos) > 1
                photo_context["suggested"] = next(
                    (g for g in grouping.suggestions(e.batch, group_photos) if e in g["members"]),
                    None,
                )
    effects = []
    if e.state == "pending" and e.mode != "catalogue":
        for k in ("location", "to_location"):
            if not e.data.get(k):
                continue
            before = e.baseline[k][1]
            qty = e.data["quantity"]
            after = (
                qty
                if e.mode == "count"
                else before + (qty if e.mode == "receive" or k == "to_location" else -qty)
            )
            effects.append((e.data[k], before, after))
    return show(
        r,
        "entry",
        "queue",
        entry=e,
        assets=refs,
        **photo_context,
        editable=editable,
        form=form,
        locations=shelf_options(),
        matches=match,
        loading=e.state in ("queued", "scanning"),
        can_sign=can_sign(r.user, e.mode),
        reviewer=reviewer,
        effects=effects,
        summary=[(cat.LABELS[k], e.data[k]) for k in cat.LABELS if e.data.get(k)],
        mode=cat.MODES[e.mode],
        **fields(form),
    )


@access()
def detail(r, pk):
    ed = get_object_or_404(Edition.objects.select_related("work"), pk=pk)
    refs = Asset.objects.filter(entry__edition=ed).select_related("drive_file")
    for a in refs:
        a.visible = bool(a.storage_path or a.drive_file and can_download(r.user, a.drive_file))
    data = cat.meta(ed)
    history = Movement.objects.filter(holding__edition=ed).select_related(
        "holding", "entry__owner", "entry__reviewer"
    )
    return show(
        r,
        "detail",
        "catalogue",
        ed=ed,
        metrics=totals(ed.holdings.all()),
        sources=refs,
        items=page(r, history),
        details=[
            (cat.LABELS[k], data[k]) for k in cat.META if k not in ("title", "author") and data.get(k)
        ],
        siblings=ed.work.editions.exclude(pk=pk),
        modes=cat.MODES.items(),
        token=uuid.uuid4(),
    )


@access("record_granth")
@require_POST
def new_count(r, pk):
    ed = get_object_or_404(Edition.objects.select_related("work"), pk=pk)
    data = {"match": ed.code, **cat.meta(ed)}
    if r.POST.get("shelf"):
        h = get_object_or_404(ed.holdings, pk=r.POST.get("shelf"))
        data.update(location=h.location, **{k: getattr(h, k) for k in cat.NUM})
    try:
        key = token(r)
    except ValidationError:
        raise Http404 from None
    e, _ = Entry.objects.get_or_create(owner=r.user, uuid=key, defaults={"data": data})
    return redirect("granth:entry", e.uuid)


@access("review_granth")
def edit(r, pk):
    ed = get_object_or_404(Edition.objects.select_related("work"), pk=pk)
    form = cat.CatalogueForm(r.POST or None, initial=cat.meta(ed), metadata_only=True)
    if r.method == "POST" and form.is_valid():
        try:
            stamp = r.POST.get("stamp")
            if stamp != ed.updated.isoformat():
                raise ValidationError("Another reviewer changed this edition. Reload and try again.")
            cat.edit_catalogue(r.user, pk, stamp, form.cleaned_data)
            messages.success(r, "Edition details updated.")
            return redirect("granth:detail", ed.pk)
        except ValidationError as ex:
            fail(r, ex)
        except IntegrityError:
            messages.error(
                r,
                "This would duplicate an existing work or edition. Check its title, author and edition details.",
            )
    return show(
        r,
        "edit",
        "catalogue",
        ed=ed,
        stamp=r.POST.get("stamp", ed.updated.isoformat()),
        form=form,
        **fields(form),
    )


@access()
def qr(r, pk):
    ed = get_object_or_404(Edition, pk=pk)
    url = sheets.link("detail", ed.pk)
    buf = io.BytesIO()
    qrcode.make(r.build_absolute_uri(url)).save(buf, format="PNG")
    return HttpResponse(buf.getvalue(), content_type="image/png")


@access()
def source(r, pk):
    a = get_object_or_404(Asset.objects.select_related("entry", "drive_file"), pk=pk)
    if not assets.can_inspect(r.user, a.entry):
        raise PermissionDenied
    if not a.storage_path and (not a.drive_file or not can_download(r.user, a.drive_file)):
        raise PermissionDenied
    try:
        path = assets.path_for(a, r.user)
    except ValidationError:
        raise Http404 from None
    if a.is_pdf or r.GET.get("original"):
        return FileResponse(
            path.open("rb"), content_type="application/octet-stream", as_attachment=True, filename=a.name
        )
    try:
        im = image_of(path)
        if "Rotated" in a.method:
            im = im.rotate(int(a.method.split()[-1][:-1]), expand=True)
        return HttpResponse(jpeg(im, 320 if "thumb" in r.GET else 1800), content_type="image/jpeg")
    except (OSError, ValueError):
        raise Http404


@access("manage_granth")
def upload_sheet(r):
    if r.method == "POST":
        try:
            if "sheet" not in r.FILES:
                raise ValidationError("Choose a spreadsheet.")
            f = r.FILES["sheet"]
            data = sheets.preview(f)
            job, _ = Batch.objects.get_or_create(
                uuid=token(r),
                kind="import",
                owner=r.user,
                defaults={"name": f.name[:250], "state": "preview", "payload": data},
            )
            return redirect("granth:batch", job.uuid)
        except ValidationError as ex:
            fail(r, ex)
    return show(r, "upload", "sheets", token=uuid.uuid4())


MIME = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def attachment(name, fmt, keys, rows):
    if fmt not in MIME:
        raise Http404
    stream = io.BytesIO()
    sheets.write_report(stream, fmt, keys, rows)
    stream.seek(0)
    return FileResponse(stream, as_attachment=True, filename=name + "." + fmt, content_type=MIME[fmt])


@access("manage_granth")
def template(r, fmt):
    return attachment("Granth-template", fmt, sheets.TEMPLATE, [])


@access("export_granth")
def reports(r):
    params = r.POST if r.method == "POST" else r.GET
    f = clean_filters(params)
    if r.GET.getlist("selected"):
        f["ids"] = ",".join(r.GET.getlist("selected"))[:3000]
    reports = {key: label for key, label in sheets.REPORTS.items() if sheets.can_report(r.user, key)}
    name = params.get("report", "physical")
    if name not in reports:
        raise Http404
    cols = sheets.columns(name)
    scans = name in sheets.SCAN_REPORTS
    photo_count = 0
    if scans:
        f = {}
        entries = sheets.scan_entries(name, r.user)
        count = entries.count()
        photo_count = Asset.objects.filter(entry__in=entries).exclude(kind="PDF").count()
    elif name == "pending":
        f = {}
        count = Entry.objects.filter(state="pending").count()
    else:
        count = sheets.catalogue({**f, **({"format": "digital"} if name == "digital" else {})}).count()
    if r.method == "POST":
        try:
            fmt = params.get("fmt")
            if fmt not in MIME:
                raise ValidationError("Select an export format.")
            keys = [k for k in cols if k in params.getlist("column")]
            if not keys:
                raise ValidationError("Choose at least one column.")
            thumbs = (
                fmt == "xlsx"
                and (scans or name in ("physical", "catalogue", "digital"))
                and bool(params.get("thumbs"))
            )
            if thumbs and count > sheets.PHOTO_LIMIT:
                raise ValidationError(f"To export more than {sheets.PHOTO_LIMIT} records, turn off photos.")
            job, _ = Batch.objects.get_or_create(
                owner=r.user,
                kind="export",
                uuid=token(r),
                defaults={
                    "name": reports[name] + " · " + fmt.upper(),
                    "payload": {
                        "fmt": fmt,
                        "report": name,
                        "filters": f,
                        "keys": keys,
                        "thumbs": thumbs,
                    },
                },
            )
            return redirect("granth:batch", job.uuid)
        except ValidationError as ex:
            fail(r, ex)
    return show(
        r,
        "reports",
        "reports",
        reports=reports.items(),
        report=name,
        scans=scans,
        photo_count=photo_count,
        photo_limit=sheets.PHOTO_LIMIT,
        cols=[(k, sheets.COLUMNS[k]) for k in cols],
        filters=f.items(),
        count=count,
        token=uuid.uuid4(),
    )


@access()
def jobs(r):
    qs = Batch.objects.filter(owner=r.user).defer("payload")
    return show(r, "jobs", "jobs", items=page(r, qs))


def get_job(r, key):
    job = get_object_or_404(Batch, uuid=key, owner=r.user)
    if not may(r.user, {"export": "export", "import": "manage", "scan": "review"}[job.kind]):
        raise PermissionDenied
    if job.kind == "export" and not sheets.can_report(r.user, job.payload["report"]):
        raise PermissionDenied
    return job


@access()
def batch(r, key):
    job = get_job(r, key)
    if r.method == "POST":
        action = r.POST.get("action")
        try:
            if job.kind == "import" and action == "apply":
                sheets.apply_batch(job, r.user)
                messages.success(r, "Import applied. Shelf counts and history have been updated.")
            elif job.kind == "scan":
                with transaction.atomic():
                    state = {
                        "pause": "paused",
                        "resume": "running",
                        "cancel": "cancelled",
                        "retry": "running",
                    }.get(action)
                    allowed = {
                        "pause": ["running"],
                        "resume": ["paused"],
                        "cancel": ["paused", "running"],
                        "retry": ["done"],
                    }
                    if not state or not Batch.objects.filter(
                        pk=job.pk, state__in=allowed[action]
                    ).update(state=state, updated=timezone.now()):
                        raise ValidationError("This job has changed. Refresh and try again.")
                    if action == "cancel":
                        job.entries.filter(state="queued").update(
                            state="skipped",
                            revision=F("revision") + 1,
                            message="Cancelled",
                        )
                    if action == "retry" and not job.entries.filter(state="failed").update(
                        state="queued", revision=F("revision") + 1, message=""
                    ):
                        raise ValidationError("No failed scans to retry.")
            else:
                raise PermissionDenied
        except ValidationError as ex:
            fail(r, ex)
        return redirect("granth:batch", key)
    context = {}
    if job.kind == "scan":
        counts = {
            i["state"]: i["n"]
            for i in job.entries.order_by().values("state").annotate(n=Count("pk"))
        }
        total = sum(counts.values())
        candidates = grouping.available(job)
        if len(candidates) > 1:
            context["candidates"] = candidates
            context["suggestions"] = grouping.suggestions(job, candidates)
        context.update(
            items=page(
                r,
                job.entries.exclude(state="grouped")
                .select_related("owner", "batch", "photo_member")
                .order_by("pk"),
            ),
            counts=counts,
            total=total,
            completed=total - counts.get("scanning", 0) - counts.get("queued", 0),
        )
    if job.kind == "import":
        context["items"] = page(r, job.payload["rows"], 50)
    return show(
        r,
        "batch",
        "jobs",
        job=job,
        loading=job.state in ("queued", "running"),
        **context,
    )


@access()
def download(r, key):
    job = get_job(r, key)
    if job.kind == "import":
        rows = [
            dict(**item["raw"], row=item["line"], errors=item["errors"])
            for item in job.payload["rows"]
            if item["errors"]
        ]
        return attachment("Granth-errors", "csv", ["row", "errors", *sheets.TEMPLATE], rows)
    if job.kind != "export" or job.state != "done" or job.updated < timezone.now() - timedelta(days=1):
        raise Http404
    f = sheets.report_file(job)
    if not f.exists():
        raise Http404
    record(
        "GRANTH_EXPORT",
        r.user,
        job,
        metadata={"report": job.payload["report"], "format": job.payload["fmt"]},
    )
    return FileResponse(
        f.open("rb"),
        as_attachment=True,
        filename="Granth-" + job.payload["report"] + f.suffix,
        content_type=MIME[job.payload["fmt"]],
    )


@access("review_granth")
def photos(r, key):
    # Reviewers can inspect the same photos in the review queue. Job management stays private.
    job = get_object_or_404(Batch, uuid=key, kind="scan")
    back = redirect("granth:batch", key) if job.owner_id == r.user.pk else redirect("granth:queue")
    if job.state not in grouping.CLOSED_BATCH:
        messages.error(r, "Wait for this scan to finish.")
        return back
    post = r.method == "POST"
    params = r.POST if post else r.GET
    choices = params.getlist("pick")
    action = params.get("action", "") if post else ""
    try:
        if action == "apart":
            grouping.separate(job, choices, r.user)
            messages.success(r, "Kept separate. You can still group these photos manually.")
            return back
        if action == "split":
            try:
                pk, revision = map(int, params.get("draft", "").split(":"))
                if pk <= 0 or revision < 0 or max(pk, revision) >= 2**63:
                    raise ValueError
            except ValueError:
                raise ValidationError("Invalid draft. Reload and try again.") from None
            grouping.split(job, pk, revision, r.user)
            messages.success(r, "Original drafts and photo labels restored.")
            return back
        if post and action != "combine":
            raise ValidationError("Unknown photo action.")
        if not choices and not post:
            available = grouping.available(job)
            return show(r, "photos", "jobs", job=job, candidates=available, back=back.url)
        group = grouping.selected(job, choices)
        initial, variants = grouping.review_fields(group)
        problems = grouping.conflicts(group)
        form = cat.CatalogueForm(r.POST if post else None, initial=initial, metadata_only=True)
        wrap_group_details(form)
        for e in group:
            e.selected_kind = params.get(f"kind-{e.pk}", e.photo.kind)
        if post and form.is_valid():
            if params.get("verified") != "yes":
                form.add_error(None, "Confirm that the photos show the same edition.")
            else:
                draft = grouping.combine(
                    job,
                    choices,
                    r.user,
                    form.cleaned_data,
                    [e.selected_kind for e in group],
                )
                messages.success(
                    r,
                    "Combined into one draft. Review it before approval. No stock changed.",
                )
                return redirect("granth:entry", draft.uuid)
        preferred = [
            "title",
            "author",
            "publisher",
            "language",
            "commentator",
            "editor",
            "translator",
            "city",
            "edition",
            "volume",
            "year",
            "isbn",
        ]
        sections = [(form[k], variants.get(k, [])) for k in preferred]
        extra = [(form[k], variants.get(k, [])) for k in cat.META if k not in preferred]
        return show(
            r,
            "photos",
            "jobs",
            job=job,
            group=group,
            conflicts=problems,
            form=form,
            check_editor=bool(variants.get("editor") and not initial.get("editor")),
            sections=sections,
            extra=extra,
            kinds=grouping.KINDS.items(),
            back=back.url,
            differences=sum(len(v) > 1 for v in variants.values()),
        )
    except ValidationError as error:
        fail(r, error)
        return back
