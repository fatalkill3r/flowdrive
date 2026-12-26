"""Bounded, reviewable shelf counts and Unicode reports."""

import csv
from collections import defaultdict
from io import BytesIO, TextIOWrapper
from itertools import islice
from zipfile import ZipFile

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.http import Http404
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.drawing.image import Image as SheetImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from apps.audit.services.audit import record
from apps.files.services.storage import StorageError
from apps.sharing.services.permissions import can_download

from .assets import MB, path_for
from .catalogue import (
    LABELS,
    META,
    MODES,
    NUM,
    CatalogueForm,
    approve,
    edition_key,
    meta,
    norm,
    phonetic,
    snapshot,
    work_key,
)
from .models import Asset, Batch, Edition, Entry, Holding, Movement
from .recognition import PHOTO_KINDS, image_of, jpeg

FILTERS = ["q", "author", "category", "publisher", "language", "location", "format", "ids"]
GROUPS = {
    "author": "Authors",
    "publisher": "Publishers",
    "category": "Categories",
    "language": "Languages",
}
SCAN_REPORTS = {
    "my_scans": "My scanned Granths",
    "all_scans": "All scanned Granths",
}
PHOTO_LIMIT = 500
REPORTS = {
    "catalogue": "Edition catalogue",
    "physical": "Physical inventory",
    **SCAN_REPORTS,
    "digital": "PDF catalogue",
    **GROUPS,
    "history": "Stock movements",
    "pending": "Pending review",
}


def can_report(user, name):
    """Recheck access on request, in the worker and again at download."""
    if name not in REPORTS or not user or not user.has_perms(["granth.view_work", "granth.export_granth"]):
        return False
    if name in SCAN_REPORTS and not user.has_perm("granth.record_granth"):
        return False
    return name not in ("pending", "all_scans") or user.has_perm("granth.review_granth")


def scan_entries(report, user):
    if report not in SCAN_REPORTS or not can_report(user, report):
        raise PermissionDenied
    # Assets move to the combined entry during grouping. A shelf adjustment or
    # spreadsheet import with no scan must never create another book row.
    qs = Entry.objects.filter(Exists(Asset.objects.filter(entry_id=OuterRef("pk")))).exclude(
        state__in=["grouped", "skipped"]
    )
    return qs.filter(owner=user) if report == "my_scans" else qs


COLUMNS = {
    "id": "Edition ID",
    "work": "Granth ID",
    **LABELS,
    "available": "Available",
    "pdf": "PDF count",
    "photos": "Photos",
    "url": "Record link",
    "verified": "Last counted",
    "total": "Total copies",
    "editions": "Editions",
    "titles": "Titles",
    "mode": "Action",
    "before": "Previous quantity",
    "date": "Date",
    "user": "Recorded by",
    "state": "Status",
    "reviewer": "Approved by",
}
TEMPLATE = [
    "id",
    "title",
    "author",
    "publisher",
    "language",
    "edition",
    "year",
    "volume",
    "location",
    *NUM,
    "category",
    "isbn",
    *[
        k
        for k in META
        if k
        not in [
            "title",
            "author",
            "publisher",
            "language",
            "edition",
            "year",
            "volume",
            "category",
            "isbn",
        ]
    ],
    "notes",
]


def catalogue(filters):
    qs = Edition.objects.select_related("work").annotate(
        has_pdf=Exists(Asset.objects.filter(entry__edition_id=OuterRef("pk"), kind="PDF"))
    )
    for k in ("publisher", "language", "category", "author"):
        if filters.get(k):
            qs = qs.filter(
                **{("work__" if k in ("category", "author") else "") + k + "__iexact": filters[k]}
            )
    if filters.get("location"):
        qs = qs.filter(holdings__key=norm(filters["location"]))
    if filters.get("format") == "digital":
        qs = qs.filter(has_pdf=True)
    if filters.get("format") == "physical":
        qs = qs.filter(pk__in=Holding.objects.filter(quantity__gt=0).values("edition"))
    if filters.get("ids"):
        qs = qs.filter(pk__in=[int(x) for x in filters["ids"].split(",") if x.isdigit() and len(x) < 14])
    if filters.get("q"):
        q = norm(filters["q"])
        search = Q(search__contains=q)
        alt = phonetic(q)
        if len(alt) > 2:
            search |= Q(search__contains=alt)
        if q[:2] in ("g-", "e-") and q[2:].isdigit() and len(q) < 16:
            search |= Q(**{("pk" if q[0] == "e" else "work_id"): int(q[2:])})
        qs = qs.filter(search)
    return qs.order_by("work__title", "pk")


def columns(report):
    if report in SCAN_REPORTS:
        return [
            "title",
            "state",
            "author",
            "publisher",
            "user",
            "date",
            "photos",
            "pdf",
            "url",
            "mode",
            "location",
            "quantity",
            "to_location",
            "id",
            "work",
            *[
                k
                for k in TEMPLATE
                if k not in ("title", "author", "publisher", "location", "quantity", "id")
            ],
        ]
    if report in GROUPS:
        return [report, "titles", "editions", "total", *NUM[1:], "available", "pdf"]
    if report == "history":
        return [
            "date",
            "mode",
            "id",
            "title",
            "location",
            "before",
            *NUM,
            "user",
            "reviewer",
            "notes",
            "url",
        ]
    if report == "pending":
        return [
            "date",
            "state",
            "title",
            "author",
            "publisher",
            "mode",
            "location",
            "quantity",
            "user",
            "url",
        ]
    if report == "physical":
        return TEMPLATE[:-1] + ["available", "verified", "work", "pdf", "photos", "url"]
    return [
        "id",
        "work",
        "title",
        "author",
        "publisher",
        "language",
        "category",
        "edition",
        "year",
        "volume",
        "total",
        "available",
        "pdf",
        "photos",
        "url",
        *[k for k in META if k not in TEMPLATE[:8] + ["category"]],
    ]


def link(name, key):
    path = reverse("granth:" + name, args=[key])
    base = settings.FLOWDRIVE_PUBLIC_URL
    prefix = settings.FORCE_SCRIPT_NAME or ""
    return base + path[len(prefix) :] if base and path.startswith(prefix + "/") else path


def when(dt):
    return timezone.localtime(dt).strftime("%Y-%m-%d %H:%M") if dt else ""


def scanned_records(report, user):
    assets = Asset.objects.select_related("drive_file").defer("text").order_by("pk")
    scans = (
        scan_entries(report, user)
        .select_related("owner", "edition__work")
        .defer("ocr", "baseline")
        .prefetch_related(Prefetch("assets", queryset=assets))
        .order_by("pk")
    )
    order = {k: i for i, k in enumerate(PHOTO_KINDS)}
    for entry in scans.iterator(chunk_size=100):
        sources = list(entry.assets.all())
        images = sorted(
            (a for a in sources if not a.is_pdf), key=lambda a: order.get(a.kind, len(order))
        )
        edition = entry.edition
        yield {
            **entry.data,
            **(meta(edition) if edition else {}),
            "title": edition.work.title if edition else entry.name,
            "state": {"ready": "Ready (draft)", "pending": "Pending review"}.get(
                entry.state, entry.get_state_display()
            ),
            "mode": MODES.get(entry.mode, entry.mode),
            "user": entry.owner.username,
            "date": when(entry.created),
            "id": edition.code if edition else entry.data.get("match", ""),
            "work": edition.work.code if edition else "",
            "url": link("detail", edition.pk) if edition else link("entry", entry.uuid),
            "images": images,
            "photos": len(images),
            "pdf": len(sources) - len(images),
        }


def records(report, filters, *, user=None):
    if report in SCAN_REPORTS:
        yield from scanned_records(report, user)
        return
    qs = catalogue(filters)
    shelf = filters.get("location")
    if report == "pending":
        for e in Entry.objects.filter(state="pending").select_related("owner").iterator():
            yield {
                **e.data,
                "user": e.owner.username,
                "date": when(e.created),
                "state": e.state,
                "url": link("entry", e.uuid),
            }
        return
    if report == "history":
        moves = Movement.objects.filter(holding__edition__in=qs).select_related(
            "entry__reviewer", "entry__owner", "holding__edition__work"
        )
        if shelf:
            moves = moves.filter(holding__key=norm(shelf))
        for m in moves.iterator():
            e = m.entry
            ed = m.holding.edition
            yield dict(
                date=when(m.created),
                id=ed.code,
                title=ed.work.title,
                mode=e.mode,
                location=m.holding.location,
                before=m.before["quantity"],
                **m.after,
                user=e.owner.username,
                reviewer=e.reviewer.username,
                notes=e.data.get("notes", ""),
                url=link("detail", ed.pk),
            )
        return
    if report == "digital":
        qs = qs.filter(has_pdf=True)
    groups = defaultdict(
        lambda: {
            "works": set(),
            "editions": 0,
            "total": 0,
            "pdf": 0,
            "damaged": 0,
            "binding": 0,
            "reserved": 0,
            "available": 0,
        }
    )
    for ed in qs.prefetch_related("holdings", "entries__assets").iterator(chunk_size=120):
        assets = [a for e in ed.entries.all() for a in e.assets.all()]
        holdings = [h for h in ed.holdings.all() if not shelf or h.key == norm(shelf)]
        pdf = sum(a.is_pdf for a in assets)
        row = {
            **meta(ed),
            "id": ed.code,
            "work": ed.work.code,
            "pdf": pdf,
            "photos": len(assets) - pdf,
            "url": link("detail", ed.pk),
            "image": next((a for a in assets if not a.is_pdf), None),
        }
        if report == "physical":
            for h in holdings:
                yield {
                    **row,
                    **{k: getattr(h, k) for k in NUM + ["location", "available"]},
                    "verified": when(h.verified),
                }
            continue
        counts = {k: sum(getattr(h, k) for h in holdings) for k in ["available", *NUM]}
        counts["total"] = counts.pop("quantity")
        if report in GROUPS:
            item = groups[row[report] or "Unspecified"]
            item["works"].add(ed.work_id)
            item["editions"] += 1
            item["pdf"] += pdf
            for k, v in counts.items():
                item[k] += v
        else:
            yield {**row, **counts}
    for key, item in sorted(groups.items()):
        yield {report: key, "titles": len(item.pop("works")), **item}


def safe(value):
    if not isinstance(value, str):
        return value
    val = "".join(c for c in value if ord(c) >= 32 or c in "\n\r\t")
    return (
        "'" + val
        if norm(val).startswith(("=", "+", "-", "@")) or val.startswith(("\r", "\n", "\t"))
        else val
    )


def write_report(output, fmt, keys, rows, *, thumbs=False, user=None, scans=False):
    header = [COLUMNS.get(k, k) for k in keys]
    if fmt == "csv":
        wrapper = TextIOWrapper(output, encoding="utf-8-sig", newline="")
        writer = csv.writer(wrapper)
        writer.writerow(header)
        for row in rows:
            writer.writerow([safe(row.get(k, "")) for k in keys])
        wrapper.flush()
        wrapper.detach()
        return
    photo_at = min(2, len(keys)) if scans else len(keys)
    photo_count = 0
    if thumbs and scans:
        # The drawing columns must be known before streaming the worksheet.
        rows = list(islice(rows, PHOTO_LIMIT + 1))
        if len(rows) > PHOTO_LIMIT:
            raise ValidationError("Too many scans to include photographs.")
        photo_count = max((len(row["images"]) for row in rows), default=0)
        header[photo_at:photo_at] = [f"Photo {i + 1}" for i in range(photo_count)]
    elif thumbs:
        photo_count = 1
        header.append("Cover")
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Scanned Granths" if scans else "Inventory")
    sheet.freeze_panes = "A2"
    photo_text = Alignment(vertical="center", wrap_text=True)
    cells = []
    for i, title in enumerate(header, 1):
        sheet.column_dimensions[get_column_letter(i)].width = max(
            18,
            min(48, len(title) + 10),
            40 if title in ("Granth title", "Record link") else 0,
            32 if scans and title in ("Original author", "Publisher") else 0,
        )
        cell = WriteOnlyCell(sheet, value=title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="3730A3")
        cells.append(cell)
    sheet.append(cells)
    n = 1
    for n, row in enumerate(rows, 2):
        values = []
        for k in keys:
            v = safe(row.get(k, ""))
            if v not in ("", None) and (k == "url" or (scans and photo_count)):
                cell = WriteOnlyCell(sheet, value=v)
                if k == "url":
                    cell.hyperlink = v
                    cell.style = "Hyperlink"
                if scans and photo_count:
                    cell.alignment = photo_text
                v = cell
            values.append(v)
        if photo_count:
            values[photo_at:photo_at] = [None] * photo_count
            images = row["images"] if scans else [row.get("image")]
            for i, asset in enumerate(images, photo_at):
                if not asset:
                    continue
                try:
                    if not asset.storage_path and (
                        not asset.drive_file_id or not can_download(user, asset.drive_file)
                    ):
                        raise PermissionDenied
                    image = SheetImage(
                        BytesIO(jpeg(image_of(path_for(asset, user)), 384 if scans else 82))
                    )
                    if scans:
                        scale = min(1, 112 / max(image.width, image.height))
                        image.width, image.height = (
                            round(image.width * scale),
                            round(image.height * scale),
                        )
                    sheet.row_dimensions[n].height = 90 if scans else 68
                    sheet.add_image(image, get_column_letter(i + 1) + str(n))
                except (
                    OSError,
                    ValueError,
                    PermissionDenied,
                    Http404,
                    StorageError,
                    ValidationError,
                ):
                    values[i] = "Photo unavailable"
        sheet.append(values)
    sheet.auto_filter.ref = "A1:" + get_column_letter(len(header)) + str(n)
    book.save(output)


def report_file(job):
    return settings.GRANTH_WORK_ROOT / f"{job.uuid}.{job.payload['fmt']}"


def generate(job, path):
    p = job.payload
    if not can_report(job.owner, p["report"]):
        raise PermissionDenied
    with path.open("wb") as output:
        write_report(
            output,
            p["fmt"],
            p["keys"],
            records(p["report"], p["filters"], user=job.owner),
            thumbs=p["thumbs"],
            user=job.owner,
            scans=p["report"] in SCAN_REPORTS,
        )


def read_rows(f):
    if f.size > 8 * MB:
        raise ValidationError("Limit spreadsheets to 8 MB.")
    if f.name.lower().endswith(".csv"):
        yield from csv.reader(TextIOWrapper(f.file, encoding="utf-8-sig", newline=""), strict=True)
    elif f.name.lower().endswith(".xlsx"):
        with ZipFile(f) as zipped:
            if len(zipped.infolist()) > 600 or sum(i.file_size for i in zipped.infolist()) > 48 * MB:
                raise ValidationError("This workbook is too large. Split it into smaller sheets.")
        f.seek(0)
        book = load_workbook(f, read_only=True, data_only=False, keep_links=False)
        try:
            sheet = book.worksheets[0]
            sheet.reset_dimensions()
            for row in sheet.iter_rows(max_col=65, max_row=2002):
                if any(cell.data_type in ("f", "e") for cell in row):
                    raise ValidationError(
                        "Replace formulas and Excel errors with values before importing."
                    )
                line = [cell.value for cell in row]
                while line and line[-1] is None:
                    line.pop()
                yield line
        finally:
            book.close()
    else:
        raise ValidationError("Use a UTF-8 CSV or Excel .xlsx workbook.")


def preview(f):
    try:
        return validate_rows(read_rows(f))
    except ValidationError:
        raise
    except Exception as ex:
        raise ValidationError(
            "Unreadable file. Use the supplied template saved as UTF-8 CSV or .xlsx."
        ) from ex


def validate_rows(rows):
    labels = {norm(COLUMNS[k]): k for k in TEMPLATE}
    labels.update({k: k for k in TEMPLATE})
    labels.update(
        {
            "name": "title",
            "granth name": "title",
            "edition id": "id",
            "qty": "quantity",
            "ग्रंथ": "title",
            "लेखक": "author",
            "प्रकाशक": "publisher",
            "मात्रा": "quantity",
            "स्थान": "location",
        }
    )
    headers = next(rows, [])
    keys = [labels.get(norm(h)) for h in headers]
    ignore = {norm(COLUMNS[k]) for k in columns("physical") if k not in TEMPLATE} | {"cover"}
    extra = [str(h) for h, k in zip(headers, keys, strict=True) if not k and norm(h) not in ignore]
    if (
        extra
        or len(keys) > 64
        or len({k for k in keys if k}) != len([k for k in keys if k])
        or not ("title" in keys or "id" in keys)
    ):
        raise ValidationError(
            "Check the template headings. Include Granth title or Edition ID, without duplicate columns. Unknown headings: "
            + ", ".join(extra)[:180]
        )
    result = []
    seen = set()
    size = 0
    for n, line in enumerate(rows, 2):
        if n > 2001:
            raise ValidationError("Use at most 2,000 data rows per import.")
        if not any(x is not None and str(x).strip() for x in line):
            continue
        raw = {k: str(v).strip() if v is not None else "" for k, v in zip(keys, line, strict=False) if k}
        size += sum(len(x) for x in raw.values())
        if size > 3000000:
            raise ValidationError("Split this file into smaller imports.")
        errors = []
        if len(line) > len(keys):
            errors.append("Too many columns.")
        if any(norm(v).startswith(("=", "+", "-", "@")) for v in raw.values()):
            errors.append("Formula-like content. Use plain text.")
        mode = "count" if raw.get("quantity") else "catalogue"
        if mode == "catalogue" and any(raw.get(k) for k in ["location", *NUM[1:]]):
            errors.append("Supply quantity for shelf counts.")
        if any(raw.get(k) and not raw[k].isdecimal() for k in NUM):
            errors.append("Use whole numbers for all quantities.")
        form = CatalogueForm({**raw, "match": raw.get("id", ""), "mode": mode})
        data = {}
        base = {}
        action = "Fix row"
        if form.is_valid():
            data = form.cleaned_data
            if data["match"] and any(raw.get(k) and norm(raw[k]) != norm(data.get(k, "")) for k in META):
                errors.append("Details disagree with this Edition ID. Edit metadata in the catalogue.")
            key = (work_key(data), edition_key(data), norm(data["location"]))
            if key in seen:
                errors.append("Duplicate edition and shelf in this file.")
            seen.add(key)
            base = snapshot(data)
            if base["edition"] and not data["match"]:
                ed = Edition.objects.select_related("work").get(pk=base["edition"])
                old = meta(ed)
                if any(data[k] and norm(data[k]) != norm(old.get(k, "")) for k in META):
                    errors.append("Existing edition has different metadata. Check the catalogue.")
            action = (
                "New edition"
                if not base["edition"]
                else ("Set shelf count" if mode == "count" else "Already catalogued")
            )
        else:
            errors.extend(f"{LABELS.get(k, k)} · {msg}" for k, v in form.errors.items() for msg in v)
        result.append(
            {
                "line": n,
                "errors": " ".join(errors),
                "raw": raw,
                "data": data,
                "baseline": base,
                "action": action,
            }
        )
    if not result:
        raise ValidationError("The sheet has no data rows.")
    return {"rows": result, "errors": sum(bool(r["errors"]) for r in result), "count": len(result)}


@transaction.atomic
def apply_batch(job, user):
    if not user.has_perm("granth.manage_granth") or job.owner_id != user.pk:
        raise PermissionDenied
    if not Batch.objects.filter(pk=job.pk, kind="import", state="preview").update(
        state="done", updated=timezone.now()
    ):
        raise ValidationError("This import has already been processed.")
    if job.payload["errors"]:
        raise ValidationError("Fix the highlighted errors and upload the file again.")
    rows = job.payload["rows"]
    for row in rows:
        if snapshot(row["data"]) != row["baseline"]:
            raise ValidationError(
                f"Row {row['line']} has changed. Upload again to review current counts."
            )
    for row in rows:
        if row["action"] == "Already catalogued":
            continue
        e = Entry.objects.create(
            owner=user, batch=job, data=row["data"], mode=row["data"]["mode"], baseline=row["baseline"]
        )
        approve(e, user)
    record("GRANTH_IMPORT", user, job, metadata={"rows": len(rows)})
