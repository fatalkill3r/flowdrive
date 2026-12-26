"""Suggest matches across a whole scan. Only a reviewer's explicit choice moves photos."""

import re
from itertools import combinations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from rapidfuzz.fuzz import ratio

from . import catalogue as cat
from .models import Batch, PhotoMember
from .recognition import DIGITS, PHOTO_KINDS

OPEN = ("ready", "returned")
CLOSED_BATCH = ("done", "cancelled")
LIMIT = 4
KINDS = {**PHOTO_KINDS, "unknown": "Other page"}
LANGUAGE = {
    "हिंदी": "hindi",
    "हिन्दी": "hindi",
    "संस्कृत": "sanskrit",
    "संस्कृतम्": "sanskrit",
    "ગુજરાતી": "gujarati",
    "मराठी": "marathi",
    "अंग्रेजी": "english",
}
PART = re.compile(
    r"(?:भाग|खंड|खण्ड|part|volume|vol\.?|book)\s*[-.:–]?\s*([0-9]+|[ivxlcdm]+\b|प्रथम|द्वितीय|तृतीय)",
    re.IGNORECASE,
)
ORDINAL = {
    "i": "1",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "प्रथम": "1",
    "द्वितीय": "2",
    "तृतीय": "3",
}
BIBLIO = ("isbn", "volume", "year", "edition", "language")


def identity(data):
    values = {}
    for key in BIBLIO:
        value = cat.norm(data.get(key, "")).translate(DIGITS)
        if key == "volume":
            match = PART.search(value) or PART.search(
                cat.norm(data.get("title", "")).translate(DIGITS)
            )
            if match:
                value = match[1]
        if key == "language":
            value = LANGUAGE.get(value, value)
        if key in ("volume", "edition", "year"):
            digits = re.findall(r"[0-9]+", value)
            if len(digits) == 1:
                value = digits[0].lstrip("0") or "0"
            elif key != "year":
                value = ORDINAL.get(re.sub(r"(संस्करण|edition)", "", value).strip(), value)
        values[key] = cat.compact(value)
    return values


def conflicts(group):
    return [
        cat.LABELS[key]
        for key in BIBLIO
        if len({e.identity[key] for e in group if e.identity[key]}) > 1
    ]


def pair_key(a, b):
    return "-".join(map(str, sorted((a.pk, b.pk))))


def available(batch, *, entry_id=None):
    if batch.kind != "scan" or batch.state not in CLOSED_BATCH:
        return []
    entries = (
        batch.entries.filter(
            state__in=OPEN,
            mode="catalogue",
            edition=None,
            owner_id=batch.owner_id,
            photo_member__isnull=True,
            assets__storage_path__gt="",
            assets__drive_file=None,
        )
        .distinct()
        .prefetch_related("assets")
        .order_by("pk")
    )
    if entry_id is not None:
        entries = entries.filter(pk=entry_id)
    photos = []
    for e in entries:
        assets = list(e.assets.all())
        if (
            len(assets) != 1
            or assets[0].is_pdf
            or e.data.get("match")
            or e.data.get("location")
            or e.data.get("quantity") is not None
        ):
            continue
        e.photo = assets[0]
        e.kind_label = KINDS.get(e.photo.kind, "Other page")
        e.choice = f"{e.pk}:{e.revision}"
        e.identity = identity(e.data)
        e.keys = {}
        for key in ("title", "author", "publisher"):
            text = e.data.get(key, "")
            if key == "author":
                text = re.sub(r"^(?:श्री|आचार्य|पूज्य|श्रीमान|पंडित|पण्डित)\s+", "", text)
            e.keys[key] = (
                cat.compact(text.translate(DIGITS)),
                cat.phonetic(text.translate(DIGITS)),
            )
        photos.append(e)
    return photos


def similarity(a, b, key):
    return max((ratio(x, y) for x, y in zip(a.keys[key], b.keys[key]) if x and y), default=0)


def evidence(a, b):
    if conflicts([a, b]):
        return None
    title, author, publisher = [similarity(a, b, k) for k in ("title", "author", "publisher")]
    identical = a.photo.checksum and a.photo.checksum == b.photo.checksum
    isbn = a.identity["isbn"] and a.identity["isbn"] == b.identity["isbn"]
    different_author = bool(a.keys["author"][0] and b.keys["author"][0] and author < 72)
    supported = author >= 80 or publisher >= 75
    if not (identical or isbn or title >= 96 or (title >= 82 and supported)):
        return None
    reasons = []
    if title >= 82:
        reasons.append("Same title" if title == 100 else "Similar titles")
    if author >= 80:
        reasons.append("Same author" if author == 100 else "Similar authors")
    elif different_author:
        reasons.append("Check authors")
    if publisher >= 75:
        reasons.append("Similar publishers" if publisher < 100 else "Same publisher")
    elif a.data.get("publisher") and b.data.get("publisher"):
        reasons.append("Check publishers")
    if identical:
        reasons.append("Identical file")
    if isbn:
        reasons.append("Same ISBN")
    strong = identical or isbn or (title >= 96 and author >= 87)
    return (
        bool(strong and not different_author and "Check publishers" not in reasons),
        reasons,
    )


def suggestions(batch, photos):
    """Require evidence between every pair. A missing volume must never bridge I and II."""
    rejected = set(batch.payload.get("apart", []))
    pairs = {}
    for a, b in combinations(photos, 2):
        key = pair_key(a, b)
        if key not in rejected and (result := evidence(a, b)):
            pairs[key] = result
    ordered = sorted(photos, key=lambda e: (e.photo.kind != "cover", e.pk))
    groups = []
    used = set()
    for strong in (True, False):
        for a in ordered:
            if a.pk in used:
                continue
            group = [a]
            reasons = []
            for b in ordered:
                if b in group or b.pk in used:
                    continue
                links = [pairs.get(pair_key(x, b)) for x in group]
                if all(link and (not strong or link[0]) for link in links):
                    group.append(b)
                    for _, text in links:
                        reasons.extend(text)
                    if len(group) >= LIMIT:
                        break
            if len(group) > 1:
                used.update(e.pk for e in group)
                groups.append(
                    {
                        "members": group,
                        "strong": strong,
                        "reasons": list(dict.fromkeys(reasons)),
                    }
                )
    return groups


def selected(batch, choices):
    current = {e.choice: e for e in available(batch)}
    if not 2 <= len(choices) <= LIMIT or len(set(choices)) != len(choices):
        raise ValidationError(f"Select 2 to {LIMIT} different photos from this scan.")
    if any(key not in current for key in choices):
        raise ValidationError(
            "A draft changed or is unavailable. Reload the scan and check your selection."
        )
    return [current[key] for key in choices]


def review_fields(group):
    # An imprint is the best evidence for edition details. Use the title page for credits.
    initial = {}
    alternatives = {}
    for key in cat.META:
        order = (
            ("imprint", "title", "cover")
            if key in (*BIBLIO, "publisher", "city", "price")
            else ("title", "cover", "imprint")
        )
        options = []
        for e in group:
            page = e.ocr.get("page", {})
            reviewed = page.get("reviewed", {}).get(key)
            raw = e.data.get(key, "")
            edited = key in e.data and e.data[key] != e.ocr.get("fields", {}).get(key, "")
            priority = order.index(e.photo.kind) if e.photo.kind in order else 3
            if reviewed:
                options.append((1, reviewed))
            if raw:
                options.append((0 if edited else 3 + priority, raw))
            if value := page.get("credits", {}).get(key):
                options.append((2, value))
        values = list(dict.fromkeys(v for _, v in sorted(options, key=lambda item: item[0])))
        if values:
            initial[key] = values[0]
            alternatives[key] = values
    # A label such as "Hindi commentator" can be misread as an editor line.
    # Keep the raw reading available, but avoid proposing it under both roles.
    editor = initial.get("editor", "")
    if editor and cat.compact(editor) in cat.compact(initial.get("commentator", "")):
        explicit = any(
            e.ocr.get("page", {}).get("reviewed", {}).get("editor") == editor
            or e.ocr.get("page", {}).get("credits", {}).get("editor") == editor
            or (e.data.get("editor") == editor and e.ocr.get("fields", {}).get("editor") != editor)
            for e in group
        )
        if not explicit:
            initial["editor"] = ""
    return initial, alternatives


def lock(batch):
    if not Batch.objects.filter(pk=batch.pk, kind="scan", state__in=CLOSED_BATCH).update(
        updated=timezone.now()
    ):
        raise ValidationError("Wait for the scan to finish before grouping.")
    batch.refresh_from_db()


def mark_apart(batch, group):
    keys = set(batch.payload.get("apart", []))
    keys.update(pair_key(a, b) for a, b in combinations(group, 2))
    batch.payload["apart"] = sorted(keys)
    batch.save(update_fields=["payload", "updated"])


@transaction.atomic
def separate(batch, choices, user):
    lock(batch)
    group = selected(batch, choices)
    mark_apart(batch, group)
    for e in group:
        row = cat.claim(e.pk, e.revision, OPEN)
        cat.history(row, user, "separate", {"entries": [x.pk for x in group]})


@transaction.atomic
def combine(batch, choices, user, values, kinds):
    lock(batch)
    group = selected(batch, choices)
    if problems := conflicts(group):
        raise ValidationError(
            "Resolve different " + ", ".join(problems) + " in the original drafts first."
        )
    if len(kinds) != len(group) or any(k not in KINDS for k in kinds):
        raise ValidationError("Choose a page type for each photograph.")
    if not values.get("title"):
        raise ValidationError("Enter a Granth title.")
    primary = group[kinds.index("cover") if "cover" in kinds else 0]
    for e, kind in zip(group, kinds):
        row = cat.claim(e.pk, e.revision, OPEN)
        PhotoMember.objects.create(
            original=row,
            combined=primary,
            asset=e.photo,
            before={
                "data": row.data,
                "state": row.state,
                "message": row.message,
                "kind": e.photo.kind,
            },
        )
        e.photo.entry = primary
        e.photo.kind = kind
        e.photo.save(update_fields=["entry", "kind"])
        if row.pk == primary.pk:
            row.data = {k: v for k, v in values.items() if k in cat.META and v}
            row.data["source_name"] = e.photo.name
            row.data["notes"] = "\n".join(
                dict.fromkeys(x.data["notes"] for x in group if x.data.get("notes"))
            )
            if len(row.data["notes"]) > cat.limit("notes"):
                raise ValidationError("Shorten the original notes before combining.")
            row.state = "ready"
        else:
            row.state = "grouped"
        row.message = ""
        row.save(update_fields=["state", "data", "message", "updated"])
        cat.history(
            row,
            user,
            "combine",
            {"draft": primary.pk, "asset": e.photo.pk, "kind": kind},
        )
    return primary


@transaction.atomic
def split(batch, pk, revision, user):
    lock(batch)
    combined = cat.claim(pk, revision, OPEN)
    if combined.batch_id != batch.pk or combined.edition_id or combined.owner_id != batch.owner_id:
        raise ValidationError("This group cannot be changed.")
    members = list(combined.photo_members.select_related("original", "asset"))
    if len(members) < 2 or {m.asset_id for m in members} != set(
        combined.assets.values_list("pk", flat=True)
    ):
        raise ValidationError("This group has changed.")
    mark_apart(batch, [m.original for m in members])
    for m in members:
        if m.original.batch_id != batch.pk or m.original.owner_id != batch.owner_id:
            raise ValidationError("This group has changed.")
        e = (
            combined
            if m.original_id == pk
            else cat.claim(m.original_id, m.original.revision, ["grouped"])
        )
        m.asset.entry = e
        m.asset.kind = m.before["kind"]
        m.asset.save(update_fields=["entry", "kind"])
        cat.history(e, user, "ungroup", {"draft": pk, "previous": e.data})
        e.data = m.before["data"]
        e.mode = "catalogue"
        e.message = m.before["message"]
        e.state = m.before["state"]
        e.save(update_fields=["state", "message", "data", "mode", "updated"])
    combined.photo_members.all().delete()


@transaction.atomic
def apply_page(batch, choice, checksum, page):
    """Install a classification only if the same unedited, eligible photo is still present."""
    lock(batch)
    row = next(
        (e for e in available(batch, entry_id=int(choice.split(":")[0])) if e.choice == choice),
        None,
    )
    if not row or row.photo.checksum != checksum or page["kind"] not in KINDS:
        raise ValidationError("The photo changed during processing.")
    if row.photo.kind == page["kind"] and row.ocr.get("page") == page:
        return False
    row.photo.kind = page["kind"]
    row.photo.save(update_fields=["kind"])
    row.ocr["page"] = page
    row.revision += 1
    row.save(update_fields=["ocr", "revision", "updated"])
    return True
