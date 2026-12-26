"""Shared validation and posting for single entries and spreadsheet imports."""

import hashlib
import re
import unicodedata

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rapidfuzz.fuzz import ratio

from apps.audit.services.audit import record
from apps.reels.hinglish import sound

from .models import Edition, Entry, Holding, Movement, Revision, Work

WORK = ["title", "author", "aliases", "category", "tags"]
PRIMARY = ["publisher", "language", "edition", "year", "volume", "isbn"]
LABELS = {
    "title": "Granth title",
    "author": "Original author",
    "publisher": "Publisher",
    "language": "Language",
    "edition": "Edition",
    "year": "Publication year",
    "volume": "Part or volume",
    "category": "Category",
    "aliases": "Alternate names and transliteration",
    "tags": "Subject tags",
    "isbn": "ISBN or ISSN",
    "commentator": "Commentator",
    "translator": "Translator",
    "editor": "Editor",
    "compiler": "Compiler",
    "institution": "Institution",
    "subtitle": "Subtitle",
    "script": "Script",
    "original_language": "Original language",
    "commentary": "Commentary title",
    "city": "Publication city",
    "samvat": "Vikram or Veer Nirvan Samvat",
    "first_year": "First publication year",
    "print_run": "Copies printed",
    "price": "Printed price",
    "printer": "Printer",
    "sponsor": "Sponsor",
    "series": "Series and number",
    "pages": "Page count",
    "type": "Literature type",
    "anuyog": "Anuyog",
    "contents": "Contents and summary",
    "location": "Location",
    "quantity": "Quantity",
    "damaged": "Damaged",
    "binding": "Needs binding",
    "reserved": "Reserved",
    "to_location": "Destination",
    "notes": "Notes",
}
EXTRA = [k for k in list(LABELS)[: list(LABELS).index("location")] if k not in WORK + PRIMARY]
META = WORK + PRIMARY + EXTRA
NUM = ["quantity", "damaged", "binding", "reserved"]
MODES = {
    "count": "Shelf count",
    "receive": "New arrivals",
    "issue": "Distribute",
    "transfer": "Transfer",
    "catalogue": "Catalogue only",
}
CATEGORIES = [
    "आगम",
    "दर्शन",
    "सिद्धान्त",
    "अध्यात्म",
    "आचार",
    "करणानुयोग",
    "द्रव्यानुयोग",
    "चरणानुयोग",
    "प्रथमानुयोग",
    "पूजा एवं विधान",
    "स्तोत्र एवं भक्ति",
    "कथा एवं चरित्र",
    "बाल साहित्य",
    "प्रवचन संग्रह",
    "पत्रिका एवं शोध",
]
LANGS = {
    "hin": "Hindi",
    "guj": "Gujarati",
    "san": "Sanskrit",
    "mar": "Marathi",
    "eng": "English",
    "auto": "Hindi, Gujarati and English",
}


def norm(s):
    return " ".join(unicodedata.normalize("NFKC", str(s)).casefold().split())


def compact(s):
    return "".join(c for c in norm(s) if unicodedata.category(c)[0] in "LMN")


def phonetic(s):
    tokens = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in norm(s)).split()
    return "".join(sound(t) for t in tokens)


def work_key(d):
    return compact(d["title"]) + "|" + compact(d.get("author", ""))


def edition_key(d):
    # Spacing, punctuation and case differences alone are not new editions.
    values = [
        norm(d.get(k, ""))
        for k in PRIMARY + ["translator", "commentator", "editor", "series", "commentary"]
    ]
    return hashlib.sha256("|".join(values).encode()).hexdigest()


def meta(ed):
    return {
        **{k: getattr(ed.work, k) for k in WORK},
        **{k: getattr(ed, k) for k in PRIMARY},
        **ed.details,
    }


def search_string(ed):
    fields = " ".join(str(x) for x in meta(ed).values())
    return norm(fields) + " " + phonetic(fields)


def get_code(raw, prefix="E"):
    if not raw:
        return None
    m = re.fullmatch(prefix + r"-?0*([1-9][0-9]{0,12})", str(raw).strip(), re.IGNORECASE)
    if not m:
        raise ValidationError("Invalid " + prefix + " identifier.")
    return int(m[1])


def lookup(raw):
    if not raw:
        return None
    ed = Edition.objects.select_related("work").filter(pk=get_code(raw)).first()
    if not ed:
        raise ValidationError("Edition ID does not exist.")
    return ed


def matches(d, fp=""):
    title = d.get("title", "")
    target = phonetic(title)
    by_photo = set()
    if fp:
        by_photo = set(
            Entry.objects.filter(state="approved", assets__fingerprint=fp).values_list(
                "edition_id", flat=True
            )
        )
    if not target and not by_photo:
        return []
    # Rank by work, then compare bibliographic details, never auto-merge a fuzzy match.
    candidates = []
    for pk, name, aliases in Work.objects.values_list("pk", "title", "aliases").iterator():
        sim = (
            max([ratio(target, phonetic(n)) for n in [name, *aliases.split(",")] if n.strip()] + [0])
            if target
            else 0
        )
        if sim >= 70:
            candidates.append((sim, pk))
    ranking = {pk: score for score, pk in sorted(candidates, reverse=True)[:10]}
    result = []
    for ed in Edition.objects.filter(Q(work_id__in=ranking) | Q(pk__in=by_photo)).select_related("work"):
        same = ed.pk in by_photo
        rank = ranking.get(ed.work_id, 0) + (60 if same else 0)
        rank += sum(
            6 if norm(meta(ed)[k]) == norm(d[k]) else -4
            for k in ("author", "publisher", "year", "volume", "edition", "language")
            if d.get(k)
        )
        result.append((rank, ed, same))
    return sorted(result, key=lambda x: -x[0])[:6]


def limit(k):
    if k in WORK:
        return Work._meta.get_field(k).max_length
    if k in PRIMARY:
        return Edition._meta.get_field(k).max_length
    if k in ("location", "to_location"):
        return 220
    return 2000 if k in ("notes", "contents") else 300


class CatalogueForm(forms.Form):
    def __init__(self, *args, metadata_only=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.metadata_only = metadata_only
        for k in META:
            attrs = {"class": "form-control"}
            if k in ("language", "category"):
                attrs["list"] = k + "-list"
            widget = (
                forms.Textarea(attrs={**attrs, "rows": 3})
                if k == "contents"
                else forms.TextInput(attrs=attrs)
            )
            self.fields[k] = forms.CharField(
                label=LABELS[k], max_length=limit(k), required=False, widget=widget
            )
        if metadata_only:
            return
        self.fields["match"] = forms.CharField(
            required=False, max_length=30, label="Use existing edition ID"
        )
        self.fields["mode"] = forms.ChoiceField(choices=MODES.items(), label="Action")
        for k in ("location", "to_location", "notes"):
            attrs = {"class": "form-control"}
            if k != "notes":
                attrs.update(list="locations", placeholder="Library / Room / Rack / Shelf")
            self.fields[k] = forms.CharField(
                max_length=limit(k), required=False, label=LABELS[k], widget=forms.TextInput(attrs=attrs)
            )
        for k in NUM:
            self.fields[k] = forms.IntegerField(
                label=LABELS[k],
                min_value=0,
                max_value=100000000,
                required=False,
                widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
            )

    def clean(self):
        d = super().clean()
        if self.errors:
            return d
        ed = lookup(d.get("match"))
        if ed:
            d.update(meta(ed))
            d["match"] = ed.code
        if not compact(d["title"]):
            self.add_error("title", "Enter the title as printed or choose an existing edition.")
        if self.metadata_only:
            return d
        mode = d["mode"]
        if mode == "catalogue":
            d.update(location="", to_location="", quantity=None, damaged=0, binding=0, reserved=0)
            return d
        if not d["location"]:
            self.add_error("location", "Enter the library and shelf.")
        if d["quantity"] is None or (d["quantity"] == 0 and mode != "count"):
            self.add_error("quantity", "Enter a quantity. Only a count can be zero.")
        for k in NUM[1:]:
            d[k] = (d[k] or 0) if mode in ("count", "receive") else 0
        if "quantity" in d and sum(d[k] for k in NUM[1:]) > (d["quantity"] or 0):
            self.add_error("quantity", "Damaged, binding and reserved copies cannot exceed the total.")
        if mode == "transfer":
            if not d["to_location"] or norm(d.get("location", "")) == norm(d["to_location"]):
                self.add_error("to_location", "Choose a different destination.")
        else:
            d["to_location"] = ""
        return d


def find_edition(d, create=False):
    if d.get("match"):
        return lookup(d["match"])
    work = Work.objects.filter(key=work_key(d)).first()
    if not work and create:
        work = Work.objects.create(key=work_key(d), **{k: d[k] for k in WORK})
    if not work:
        return None
    key = edition_key(d)
    ed = Edition.objects.filter(work=work, key=key).first()
    if not ed and create:
        ed = Edition(
            work=work, key=key, details={k: d[k] for k in EXTRA if d[k]}, **{k: d[k] for k in PRIMARY}
        )
        ed.search = search_string(ed)
        ed.save()
    return ed


def snapshot(d):
    ed = find_edition(d)
    result = {"edition": ed.pk if ed else None}
    if ed:
        result["metadata"] = ed.updated.isoformat()
    if d["mode"] != "catalogue":
        for key in ("location", "to_location"):
            if d.get(key):
                h = Holding.objects.filter(edition=ed, key=norm(d[key])).first() if ed else None
                result[key] = [h.revision, h.quantity, h.available] if h else [0, 0, 0]
    return result


def history(entry, user, action, details):
    Revision.objects.create(entry=entry, actor=user, action=action, details=details)
    record(
        "GRANTH_" + action.upper(),
        user,
        entry,
        metadata={"edition_id": entry.edition_id, "revision": entry.revision},
    )


def post_stock(entry, ed):
    d = entry.data
    if d["mode"] == "catalogue":
        return
    for field in ("location", "to_location"):
        if not d[field]:
            continue
        h, _ = Holding.objects.get_or_create(
            edition=ed, key=norm(d[field]), defaults={"location": d[field]}
        )
        before = {k: getattr(h, k) for k in NUM}
        if d["mode"] == "count":
            for k in NUM:
                setattr(h, k, d[k])
            h.verified = timezone.now()
        elif d["mode"] == "receive":
            for k in NUM:
                setattr(h, k, before[k] + d[k])
        elif field == "to_location":
            h.quantity += d["quantity"]
        else:
            if h.available < d["quantity"]:
                raise ValidationError(f"Only {h.available} available copies on this shelf.")
            h.quantity -= d["quantity"]
        h.revision += 1
        h.save()
        Movement.objects.create(
            entry=entry, holding=h, before=before, after={k: getattr(h, k) for k in NUM}
        )


def approve(entry, user):
    # Caller holds the submission write lock. Roll back both sides of a transfer together.
    ed = find_edition(entry.data, True)
    entry.edition = ed
    post_stock(entry, ed)
    entry.state = "approved"
    entry.reviewer = user
    entry.message = ""
    entry.save()
    history(entry, user, "approved", entry.data)


@transaction.atomic
def edit_catalogue(user, pk, stamp, d):
    if not Edition.objects.filter(pk=pk, updated=stamp).update(updated=timezone.now()):
        raise ValidationError("Another reviewer changed this record. Reload before editing.")
    ed = Edition.objects.select_related("work").get(pk=pk)
    old = meta(ed)
    w = ed.work
    w.key = work_key(d)
    for k in WORK:
        setattr(w, k, d[k])
    w.save()
    for k in PRIMARY:
        setattr(ed, k, d[k])
    ed.key = edition_key(d)
    ed.details = {k: d[k] for k in EXTRA if d[k]}
    ed.save()
    for sibling in w.editions.all():
        sibling.search = search_string(sibling)
        sibling.save(update_fields=["search", "updated"])
    record("GRANTH_METADATA_CHANGED", user, metadata={"edition": ed.code, "before": old, "after": d})


def claim(pk, revision, allowed):
    if not Entry.objects.filter(pk=pk, revision=revision, state__in=allowed).update(
        revision=F("revision") + 1
    ):
        raise ValidationError("This entry changed or was already processed. Reload to continue.")
    return Entry.objects.get(pk=pk)
