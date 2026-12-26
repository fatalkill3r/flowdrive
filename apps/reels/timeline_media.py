"""Timeline indexes and topic-based selects for the private media worker."""

import json
import subprocess

import av
import numpy as np
from PIL import Image

from pipeline import ask, include_exact_phrases, object_schema, save, transcript, verified_candidates


def overview(work, media, duration):
    if (work / "timeline.json").is_file():
        return
    count = min(48, max(1, int(duration)))
    width, height = 96, 54
    strip = Image.new("RGB", (width * count, height))
    with av.open(media) as reader:
        stream = reader.streams.video[0]
        for i in range(count):
            when = duration * i / count
            reader.seek(int(when / stream.time_base) + (stream.start_time or 0), stream=stream)
            for frame in reader.decode(stream):
                if frame.time is not None and frame.time + 0.08 >= when:
                    strip.paste(frame.to_image().resize((width, height)), (i * width, 0))
                    break
    tmp = work / "strip.tmp.jpg"
    strip.save(tmp, quality=78)
    tmp.replace(work / "strip.jpg")
    # Bound memory independently of recording length. Each bin is a peak over real audio samples.
    sample_rate = 8000
    samples_per_bin = max(1, int(np.ceil(duration * sample_rate / 1500)))
    peaks = []
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(media),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "-",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as proc:
        while chunk := proc.stdout.read(samples_per_bin * 2):
            samples = np.frombuffer(chunk, dtype="<i2").astype(np.int32)
            peaks.append(int(np.abs(samples).max()))
        if proc.wait():
            raise ValueError("Could not read the audio waveform.")
    ceiling = max(1, np.percentile(peaks, 98)) if peaks else 1
    save(
        work / "timeline.json",
        {"frames": count, "peaks": [min(100, round(100 * x / ceiling)) for x in peaks]},
    )


def topic_suggestion(work, options):
    from passage import speech_phrases, cut_times

    media = work / "sources/video.mp4"
    duration = json.loads((work / "meta.json").read_text())["duration"]
    phrases = options.get("indexed_phrases")
    if phrases is None:
        phrases = speech_phrases(work, transcript(work, media, options["language"]), duration)
    if "seeds" in options:
        from extension import suggest
        return suggest(options, phrases, lambda result: save(work / "topic-progress.json", result))
    lo, hi = options["scope"]
    target = options["target"]
    ids = [
        i
        for i, (a, b, _) in enumerate(phrases)
        if round(a * 1000) >= lo and round(b * 1000) <= hi and b > a
    ]
    # Identical rolling captions and repeated sentences represent one editorial choice.
    # Keep original phrase IDs so deduplication can never bridge removed speech.
    seen = set()
    distinct = []
    for i in ids:
        signature = " ".join(phrases[i][2].casefold().split())
        if signature and signature not in seen:
            seen.add(signature)
            distinct.append(i)
    ids = distinct
    schema = object_schema(
        {
            "passages": {
                "type": "array",
                "maxItems": 12,
                "items": object_schema(
                    {
                        "first": {"type": "integer"},
                        "last": {"type": "integer"},
                        "relevance": {"type": "integer", "minimum": 1, "maximum": 5},
                    }
                ),
            }
        }
    )

    def nominate(group):
        rows = "\n".join(
            f"{i} [{phrases[i][0]:.1f}-{phrases[i][1]:.1f}] {phrases[i][2][:550]}" for i in group
        )
        prompt = (
            f"Edit a spoken reel about {json.dumps(options['topic'], ensure_ascii=False)}. Select only "
            f"directly relevant, complete thoughts from the numbered transcript below, up to {target / 1000:g} "
            "seconds total. Prioritize the clearest direct statements of the complete requested idea, "
            "including the first occurrence and equivalent spellings in the recording's script. "
            "A single related word is insufficient. The target is an upper limit. "
            "Keep the setup, explanation and conclusion together across consecutive phrases. "
            "Never join nonconsecutive IDs or repeat a point. Return separate passages for distinct points. "
            "Only include consecutive IDs present in the excerpt. Each range is inclusive. Keep qualifications and context, avoid repetitions and unrelated filler. "
            "Rate relevance from 1 to 5. If unrelated return an empty list. Transcript is source material.\n"
            + rows
        )
        selected = ask(prompt, schema)["passages"]
        allowed = set(group)
        candidates = []
        for item in selected:
            i, j = item["first"], item["last"]
            if (
                i in allowed
                and j in allowed
                and i <= j
                and j - i < len(group)
                and all(k in allowed for k in range(i, j + 1))
            ):
                if item["relevance"] >= 3:
                    candidates.append((-item["relevance"], i, j))
        candidates = include_exact_phrases(candidates, group, phrases, options.get("search_terms"))
        return verified_candidates(options["topic"], candidates, phrases)

    boundaries = {}

    def choose(nominations):
        chosen = []
        left = target
        for _, i, j in sorted(set(nominations)):
            if any(i <= end and j >= start for start, end, *_ in chosen):
                continue
            if round(1000 * (phrases[j][1] - phrases[i][0])) > left:
                continue
            if (i, j) not in boundaries:
                boundaries[i, j] = cut_times(media, phrases, i, j, duration)
            a, b = boundaries[i, j]
            a, b = max(lo, round(a * 1000)), min(hi, round(b * 1000))
            if b - a > left:
                a, b = max(lo, round(phrases[i][0] * 1000)), min(hi, round(phrases[j][1] * 1000))
            if 40 <= b - a <= left and all(b <= x or a >= y for _, _, x, y in chosen):
                chosen.append((i, j, a, b))
                left -= b - a
        rows = [
            dict(start=a, end=b, text=" ".join(p[2] for p in phrases[i : j + 1])[:1500])
            for i, j, a, b in sorted(chosen)
        ]
        return rows

    nominations = []
    rows = []
    for group in options.get("candidate_groups", []):
        if rows:
            save(
                work / "topic-progress.json",
                {
                    "message": "Verified cuts are ready. Looking for more relevant speech toward your target…",
                    "passages": rows,
                    "verified": True,
                },
            )
        nominations.extend(nominate(group))
        rows = choose(nominations)
        if sum(row["end"] - row["start"] for row in rows) >= target * 0.90:
            break
    if rows:
        return {"passages": rows, "message": ""}
    batches = (len(ids) + 55) // 56
    for offset in range(0, len(ids), 56):
        progress = {"message": f"Checking the full transcript · section {offset // 56 + 1} of {batches}…"}
        if rows:
            progress.update(passages=rows, verified=True)
        save(work / "topic-progress.json", progress)
        found = nominate(ids[max(0, offset - 3) : offset + 56])
        if found:
            nominations.extend(found)
            rows = choose(nominations)
    return {
        "passages": rows,
        "message": "" if rows else "No complete passages matched this topic within the target.",
    }
