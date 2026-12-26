"""Frame-accurate output clock and subject framing shared by editor and renderer."""

import math

PICTURE_VERSION = 5


def new_effects():
    return {
        "join": 300, "autoCover": True, "fadeIn": 400, "fadeOut": 600, "speechTail": True,
        "autoLight": True, "autoSpeaker": True,
    }


def validate(value, ranges):
    if not isinstance(value, dict):
        raise ValueError("Invalid reel effects.")
    result = {}
    for key, default, low, high in (
        ("zoom", 100, 10, 400),
        ("vertical", None, 0, 100),
        ("fadeIn", 0, 0, 3000),
        ("fadeOut", 0, 0, 3000),
        ("join", 0, 0, 1000),
        ("voiceGain", 0, 0, 12),
    ):
        v = value.get(key, default)
        if v is None and key == "vertical":
            continue
        if type(v) not in (int, float) or not math.isfinite(v) or not low <= v <= high:
            raise ValueError(f"Invalid reel setting: {key}.")
        result[key] = v
    for key in ("fit", "autoCover", "speechTail", "autoLight", "autoSpeaker", "autoVoice"):
        v = value.get(key, False)
        if type(v) is not bool:
            raise ValueError("Invalid framing or cover selection.")
        result[key] = v
    overrides = value.get("joins", {})
    if not isinstance(overrides, dict) or len(overrides) > 128:
        raise ValueError("Invalid transitions.")
    result["joins"] = {}
    for previous, following in zip(ranges, ranges[1:]):
        key = f"{previous[1]}-{following[0]}"
        if key in overrides:
            v = overrides[key]
            if type(v) is not int or not 0 <= v <= 1000:
                raise ValueError("Invalid transition duration.")
            result["joins"][key] = v
    return result


def merged_ranges(ranges):
    result = []
    for a, b in sorted((start, end) for start, end in ranges):
        if b <= a:
            continue
        if result and a <= result[-1][1]:
            result[-1][1] = max(b, result[-1][1])
        else:
            result.append([a, b])
    return result


def timeline(ranges, effects):
    frames, overlaps = [], []
    total_ms = previous_frame = 0
    for a, b in ranges:
        total_ms += b - a
        frame = (total_ms * 30 + 500) // 1000
        frames.append(frame - previous_frame)
        previous_frame = frame
    budget = max(0, previous_frame - 30)
    for i, (left, right) in enumerate(zip(ranges, ranges[1:])):
        key = f"{left[1]}-{right[0]}"
        requested = effects.get("joins", {}).get(key, effects.get("join", 0))
        n = (
            min(int(requested * 0.03 + 0.5), frames[i] // 2, frames[i + 1] // 2, budget)
            if left[1] < right[0]
            else 0
        )
        overlaps.append(n)
        budget -= n
    return frames, overlaps


def tail_frames(effects):
    return int(effects.get("fadeOut", 0) * 0.03 + 0.5) if effects.get("speechTail") else 0


def finished_frames(ranges, effects):
    frames, overlaps = timeline(ranges, effects)
    return sum(frames) - sum(overlaps) + (tail_frames(effects) if ranges else 0)


def move_cover(ranges, updated, effects, cover):
    """Keep the chosen source frame when new spoken passages precede it."""

    def offsets(rows):
        counts, joins = timeline(rows, effects)
        offset = 0
        for i, (a, b) in enumerate(rows):
            if i:
                offset -= joins[i - 1]
            yield a / 1000, b / 1000, offset / 30
            offset += counts[i]

    anchor = None
    for a, b, offset in offsets(ranges):
        if offset <= cover < offset + b - a:
            anchor = a + cover - offset
            break
    if anchor is not None:
        for a, b, offset in offsets(updated):
            if a <= anchor < b:
                cover = offset + anchor - a
                break
    frames, joins = timeline(updated, effects)
    return min(max(0, cover), max(0, (sum(frames) - sum(joins)) / 30 - 0.04))


def output_size(fmt, w, h, preview=False):
    """Even square-pixel dimensions. Preserve smaller original recordings."""
    limit = 640 if preview and fmt else 1920
    short = limit * 9 // 16
    if fmt == "landscape":
        return limit, short
    if fmt == "original":
        factor = min(1, limit / max(w, h), short / min(w, h))
        return tuple(max(2, 2 * round(x * factor / 2)) for x in (w, h))
    return short, limit


def render_sections(ranges):
    """Bound analysis/encoder working sets without introducing editorial joins."""
    sections = []
    for start, end in ranges:
        count = math.ceil((end - start) / 120000)
        for i in range(count):
            stop = start + (end - start) // (count - i)
            sections.append([start, stop])
            start = stop
    return sections


def geometry(w, h, width, height, center, effects, subject=None):
    framed = (width, height) == (1080, 1360)
    scale = (
        min(width / w, height / h)
        if effects.get("fit")
        else max(width / w, height / h) / (0.96 if framed else 1)
    )
    scale *= effects.get("zoom", 100) / 100
    y = effects.get("vertical", 0 if framed and not effects.get("fit") else 50) / 100
    x = center / 100
    even = lambda n: max(2, int(n / 2) * 2)
    cw, ch = min(w, even(width / scale)), min(h, even(height / scale))
    sw, sh = min(width, even(cw * scale)), min(height, even(ch * scale))
    left = int((w - cw) * x / 2) * 2
    top = int((h - ch) * y / 2) * 2
    if subject:
        sx, sy = subject
        left = f"'clip(({sx})*iw-{cw}*.5,0,iw-{cw})'"
        top = f"'clip(({sy})*ih-{ch}*.36,0,ih-{ch})'"
    return (
        f"crop={cw}:{ch}:{left}:{top},scale={sw}:{sh},"
        f"pad={width}:{height}:{int((width - sw) * x / 2) * 2}:{int((height - sh) * y / 2) * 2}:black"
    )


def edge_times(duration, effects):
    start, end = (effects.get(k, 0) / 1000 for k in ("fadeIn", "fadeOut"))
    factor = min(1, max(0, duration - 1 / 30) / max(0.001, start + end))
    return start * factor, end * factor


def cover_time(duration, effects, explicit):
    if explicit > 0 or not effects.get("autoCover"):
        return explicit
    opening, _ = edge_times(duration, effects)
    return min(max(0, duration - 1 / 30), math.ceil(opening * 30) / 30)
