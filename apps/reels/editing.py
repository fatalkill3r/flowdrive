"""Validate edits in source milliseconds. Source intervals include the start time and exclude the end time."""

import math
from .effects import validate, timeline, tail_frames


LONG_FORMATS = ("original", "vertical", "landscape")


def manual_format(workflow, value):
    if value != "" and (workflow != "manual" or value not in LONG_FORMATS):
        raise ValueError("Choose a valid format in the manual editor.")
    return value


def intervals(rows, duration):
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError("Use up to 64 passages per reel.")
    end = 0
    for row in rows:
        if not isinstance(row, list) or len(row) != 2 or any(type(x) is not int for x in row):
            raise ValueError("Each passage needs a start and an end.")
        a, b = row
        if not (end <= a < b <= duration and b - a >= 40):
            raise ValueError(
                "Keep passages in time order, within the recording, and at least one frame long."
            )
        end = b
    return rows


def read_edit(clip, row, duration, exporting):
    ranges = intervals(row["ranges"], duration)
    a, b = row["marks"]
    if any(type(x) is not int for x in (a, b)) or not 0 <= a < b <= duration:
        raise ValueError("Set the start time before the end time, within the recording.")
    exposure, center, cover = map(float, (row["exposure"], row["center"], row["cover"]))
    if not (math.isfinite(exposure) and -2 <= exposure <= 2 and 0 <= center <= 100):
        raise ValueError("Check the exposure and framing.")
    runtime = sum(end - start for start, end in ranges)
    clip.effects = validate(row.get("effects", clip.effects), ranges)
    if cover > 0:
        clip.effects["autoCover"] = False
    frames, overlaps = timeline(ranges, clip.effects)
    finished = min(runtime, round((sum(frames)-sum(overlaps))*1000/30)) if any(overlaps) else runtime
    if not 0 <= cover <= max(0, finished - 40):
        raise ValueError("Choose a cover frame within the kept passages.")
    if type(row["included"]) is not bool or not isinstance(row["title"], str):
        raise ValueError("Check the reel title and export selection.")
    title = row["title"].strip()
    if len(title) > 100:
        raise ValueError("Use a title of up to 100 characters.")
    if exporting and row["included"]:
        if clip.job.workflow == "topic_reels":
            if not title or not (2700 <= sum(frames)-sum(overlaps) and sum(frames)-sum(overlaps)+tail_frames(clip.effects) <= 3600):
                raise ValueError(f"Reel {clip.number} needs a title and a finished length of 90–120 seconds including transitions and the closing fade.")
        elif clip.job.workflow == "manual" and clip.job.manual_format:
            if not title or runtime < 1000:
                raise ValueError(f"Video {clip.number} needs a title and at least one second of footage.")
        elif not title or not 1000 <= runtime <= 120000 or sum(frames)-sum(overlaps)+tail_frames(clip.effects) > 3600:
            raise ValueError(f"Reel {clip.number} needs a title and 1–120 seconds including the closing fade.")
    excerpt = row.get("excerpt", clip.excerpt)
    if not isinstance(excerpt, str) or len(excerpt) > 3500:
        raise ValueError("Invalid passage transcript.")
    clip.excerpt = excerpt
    clip.title, clip.included = title, row["included"]
    clip.start, clip.end, clip.ranges = a / 1000, b / 1000, ranges
    clip.center, clip.cover, clip.exposure = center, cover / 1000, exposure


def editor_row(clip):
    return dict(
        effects=clip.effects,
        number=clip.number,
        title=clip.title,
        included=clip.included,
        ranges=clip.kept,
        marks=[round(clip.start * 1000), round(clip.end * 1000)],
        center=clip.center,
        exposure=clip.exposure,
        cover=round(clip.cover * 1000),
        excerpt=clip.excerpt,
    )
