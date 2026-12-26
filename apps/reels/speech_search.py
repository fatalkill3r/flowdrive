"""Find occurrences in authorized passages. Token offsets always refer to the source text."""
from dataclasses import dataclass
from django.db import connection
from django.db.models.expressions import RawSQL

from .hinglish import equivalent, near, sound
from .pipeline import words

MAX_WORDS = 24


def index_sounds(passages):
    records = []
    for row in passages:
        owned = row.searchable[:row.prefix_length].split()
        tail = row.searchable[row.prefix_length:].split()
        head = " ".join(map(sound, owned))
        records.append((row.pk, head, " ".join([head, *map(sound, tail)])))
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT OR REPLACE INTO reels_spoken_sounds(rowid, owned, window) VALUES (%s,%s,%s)", records
        )
    return len(records)


@dataclass(frozen=True, slots=True)
class Hit:
    pk: int
    position: int
    offset: int  # zero-based word in the first caption
    length: int  # source words, possibly crossing a caption boundary
    kind: str


def _occurrences(row, tokens, target, exact, approximate):
    pk, position, searchable, prefix = row
    head = searchable[:prefix].split()
    # Only the starting caption owns the hit. The extra words already stored in
    # searchable let us check the end without fetching another caption per hit.
    window = head + searchable[prefix:].split() if " " in target else head
    for i, word in enumerate(head):
        if window[i:i + len(tokens)] == tokens:
            yield Hit(pk, position, i, len(tokens), "exact")
            continue
        if exact:
            continue
        key = sound(word)
        if not target.startswith(key):
            continue
        end = i + 1
        while len(key) < len(target) and end < len(window):
            key += " " + sound(window[end])
            end += 1
        if key != target or end - i > MAX_WORDS:
            continue
        actual = window[i:end]
        if not approximate and len(actual) == len(tokens) and not all(
            equivalent(a, b) for a, b in zip(tokens, actual)
        ):
            continue
        yield Hit(pk, position, i, end - i, "similar" if approximate else "smart")


def _near_keys(key):
    if not (6 <= len(key) <= 40 and key.isascii() and key.isalpha()):
        return
    # Only use vocabulary terms to seed candidates. They are never returned to a client.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT term FROM reels_spoken_vocab WHERE term >= %s AND term < %s",
            (key[:2], key[:2] + "{"),
        )
        for (term,) in cursor:
            if term != key and near(key, term):
                yield term


def find_hits(rows, tokens, *, exact=False):
    if not 1 <= len(tokens) <= MAX_WORDS:
        return []
    # pipeline.words() limits input to letters, marks and numbers. Quote as
    # phrases so operators and user-supplied punctuation never become FTS syntax.
    tokens = list(tokens)
    exact = exact or (len(tokens) == 1 and tokens[0].isascii() and len(tokens[0]) < 3)
    key = " ".join(tokens if exact else map(sound, tokens))

    def collect(target, approximate=False):
        if exact:
            ids = RawSQL("SELECT rowid FROM reels_spoken_fts WHERE reels_spoken_fts MATCH %s", (f'"{target}"',))
        else:
            column = "window" if " " in target else "owned"
            ids = RawSQL("SELECT rowid FROM reels_spoken_sounds WHERE reels_spoken_sounds MATCH %s",
                         (f'{column} : "{target}"',))
        candidates = rows.filter(pk__in=ids).order_by("transcript_id", "position").values_list(
            "pk", "position", "searchable", "prefix_length"
        )
        return [hit for row in candidates.iterator(chunk_size=512) for hit in _occurrences(row, tokens, target, exact, approximate)]

    hits = collect(key)
    if not hits and not exact and len(tokens) == 1:
        for alternative in _near_keys(key):
            hits.extend(collect(alternative, approximate=True))
    # Preserve chronological order within each confidence level.
    hits.sort(key=lambda h: h.kind != "exact")
    return hits


def last_passage(row, hit):
    remaining = hit.offset + hit.length - len(words(row.text))
    if remaining <= 0:
        return row
    for following in row.transcript.passages.filter(position__gt=row.position).order_by("position").iterator():
        remaining -= len(words(following.text))
        if remaining <= 0:
            return following
    return None
