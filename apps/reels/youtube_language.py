"""Read the original audio and caption language from YouTube extractor metadata."""

import re
from urllib.parse import parse_qs, urlsplit


def language_code(tag):
    code = (tag or "").lower().split("-")[0]
    return code if re.fullmatch(r"[a-z]{2,3}", code) and code not in {"und", "mul", "zxx"} else ""


def original_language(info):
    for fmt in info.get("formats") or ():
        if fmt.get("acodec") != "none" and (fmt.get("language_preference") or 0) >= 10:
            lang = language_code(fmt.get("language"))
            if lang:
                return lang
    originals = {
        language_code(key) for key in info.get("automatic_captions") or {} if key.endswith("-orig")
    }
    originals.discard("")
    if len(originals) == 1:
        return originals.pop()
    languages = {
        language_code(f.get("language")) for f in info.get("formats") or () if f.get("acodec") != "none"
    }
    if len(languages - {""}) > 1:
        return ""
    return language_code(info.get("language"))


def native_caption_urls(info, language):
    if not language:
        return
    for tracks in (info.get("subtitles") or {}, info.get("automatic_captions") or {}):
        for tag, entries in sorted(tracks.items(), key=lambda item: not item[0].endswith("-orig")):
            if language_code(tag) != language:
                continue
            for entry in entries:
                url = entry.get("url")
                if not url or entry.get("ext") != "json3":
                    continue
                query = parse_qs(urlsplit(url).query)
                track_lang = language_code(query.get("lang", [""])[0])
                if "tlang" not in query and (not track_lang or track_lang == language):
                    yield url


def caption_language(info, requested="auto"):
    """An explicit choice can resolve missing metadata, never override a known original."""
    source = original_language(info)
    if source or requested != "hi":
        return source
    # An unlabelled video might have unrelated manually translated subtitles.
    # Only trust an original Hindi ASR track when the source label is ambiguous.
    if "hi-orig" in (info.get("automatic_captions") or {}):
        return "hi"
    return ""


def caption_segments(data, duration=None):
    """Require ordered, time-coded text. An error response or a stray header is not a transcript."""
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        return []
    rows = []
    for event in data["events"]:
        if not isinstance(event, dict):
            return []
        pieces = event.get("segs") or []
        if not isinstance(pieces, list) or not all(
            isinstance(p, dict)
            and isinstance(p.get("utf8", ""), str)
            and type(p.get("tOffsetMs", 0)) is int
            and p.get("tOffsetMs", 0) >= 0
            for p in pieces
        ):
            return []
        text = "".join(p.get("utf8", "") for p in pieces).strip()
        if not text:
            continue
        ms = event.get("tStartMs")
        span = event.get("dDurationMs", 0)
        if type(ms) is not int or type(span) is not int or ms < 0 or span < 0:
            return []
        start = round(ms / 1000, 2)
        if (rows and start < rows[-1][0]) or (duration and start > duration + 1):
            return []
        rows.append([start, round((ms + span) / 1000, 2), text])
    if not rows:
        return []
    if duration and duration > 120 and rows[-1][1] < duration * 0.5:
        return []
    return rows
