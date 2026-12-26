"""Browse the recording's existing speech index in source-time order."""
from bisect import bisect_left
from functools import lru_cache

from .models import Transcript
from .pipeline import words
from .hinglish import RELATED, sound
from .speech_search import MAX_WORDS, find_hits
from .transcripts import document

PAGE_SIZE = 32


@lru_cache(maxsize=12)
def caption_words(pk, key):
    captions = Transcript.objects.values_list("captions", flat=True).get(pk=pk, key=key)
    timed = []
    for event in (captions or {}).get("events", []):
        pieces = [p for p in event.get("segs", []) if p.get("utf8", "").strip()]
        for i, piece in enumerate(pieces):
            offset = piece.get("tOffsetMs", 0 if i == 0 else None)
            start = event.get("tStartMs")
            if type(start) is int and type(offset) is int:
                timed.append((start + offset, piece["utf8"].strip()))
    timed.sort()
    return [t for t, _ in timed], timed


def timed_words(row, times, tokens):
    a, b = row["start"], row["end"]
    selection = tokens[bisect_left(times, a):bisect_left(times, b)]
    if not selection or selection[0][0] != a or " ".join(t for _, t in selection) != row["text"]:
        return []
    ends = [t for t, _ in selection[1:]] + [b]
    if any(end - start < 40 or len(text.split()) != 1 for (start, text), end in zip(selection, ends)):
        return []
    return [[start, end, text] for (start, text), end in zip(selection, ends)]


def mark_paragraphs(rows):
    """Group original captions at pauses and sentence ends, keeping their cut points intact."""
    word_count = 0
    previous_end = None
    sentence_ended = False
    for row in rows:
        gap = row["start"] - previous_end if previous_end is not None else 0
        natural_break = word_count >= 55 and (sentence_ended or gap >= 850)
        if previous_end is None or gap >= 2500 or natural_break or word_count >= 105:
            row["paragraph_start"] = True
            word_count = 0
        word_count += len(row["text"].split())
        previous_end = row["end"]
        sentence_ended = row["text"].rstrip('"\'”’)]').endswith((".", "?", "!", "।", "॥", "…"))


def page(job, params):
    if job.source_id and job.source_checksum != job.source.checksum:
        return {"state": "changed"}
    doc = document(source=job.source, job=job, language=job.language)
    if not doc or doc.status != "ready":
        return {"state": doc.status if doc else "unavailable"}
    rows = doc.passages.order_by("position")
    last = rows.order_by("-position").values_list("position", flat=True).first()
    if last is None:
        return {"state": "silent"}
    first = min(last, max(0, int(params.get("first", 0))))
    query = params.get("q", "").strip()[:200]
    hit = None
    search = {}
    if query:
        tokens = words(query)
        exact = params.get("exact") == "1"
        hits = find_hits(rows, tokens, exact=exact)
        search = {
            "matches": [[h.position, h.offset, h.length, h.kind] for h in hits],
            "too_long": len(tokens) > MAX_WORDS,
            "related": RELATED.get(sound(tokens[0])) if not exact and len(tokens) == 1 else None,
        }
        # The current editor navigates occurrences locally, including repeats
        # in one caption. Keep passage cursors working for already-open tabs.
        if params.get("layout") == "matches":
            return {"state": "ready", **search}
        if hits:
            hit = hits[0].position
            if params.get("direction"):
                backwards = params.get("direction") == "previous"
                cursor = int(params.get("cursor", last + 1 if backwards else -1))
                ordered = sorted({h.position for h in hits}, reverse=backwards)
                hit = next((i for i in ordered if i < cursor), ordered[0]) if backwards else next(
                    (i for i in ordered if i > cursor), ordered[0]
                )
            first = max(0, hit - 3)
    elif "at" in params:
        position = rows.filter(end__gt=int(params["at"])).values_list("position", flat=True).first()
        first = max(0, (last if position is None else position) - 3)
    if hit is not None or "at" in params:
        first = min(first, max(0, last - PAGE_SIZE + 1))
    full = params.get("layout") == "paragraphs"
    fields = rows.values("position", "start", "end", "text")
    data = list(fields if full else fields.filter(position__gte=first)[:PAGE_SIZE])
    if full:
        mark_paragraphs(data)
    if doc.provenance == "youtube-captions":
        times, tokens = caption_words(doc.pk, doc.key)
        for row in data:
            row["words"] = timed_words(row, times, tokens)
    return {"state": "ready", **search, "rows": data, "hit": hit, "total": last + 1,
            "previous": max(0, first - PAGE_SIZE) if first and not full else None,
            "next": first + len(data) if not full and data[-1]["position"] < last else None}
