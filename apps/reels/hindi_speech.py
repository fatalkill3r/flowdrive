"""Bounded Hindi recognition. Do not use compressed byte length as a proxy for repetition."""

import math
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor

RATE = 16000


class UnclearSpeech(ValueError):
    """Do not publish an index or suggest clips from unreliable speech."""


def repeated(text):
    # Test repeated words, including whole phrase loops, rather than repeated UTF-8 prefixes.
    tokens = re.findall(r"[\u0900-\u0963a-z0-9]+", text.casefold())
    for size in range(1, min(13, len(tokens) // 3 + 1)):
        consecutive = 0
        for i in range(size, len(tokens)):
            consecutive = consecutive + 1 if tokens[i] == tokens[i - size] else 0
            if consecutive >= max(9, 3 * size):
                return True
    # Whisper can also loop inside a single word (often during chanting).
    if any(len(token) >= 24 and re.search(r"(.{1,12})\1{7,}", token) for token in tokens):
        return True
    return False


def issues(text):
    problems = []
    if any(c == "\ufffd" or unicodedata.category(c) == "Cs" for c in text):
        problems.append("damaged characters")
    if any(
        c.isalpha()
        and not (
            "\u0900" <= c <= "\u097f" or unicodedata.name(c, "").startswith("LATIN ")
        )
        for c in text
    ):
        problems.append("unexpected script")
    if repeated(text):
        problems.append("repeated phrase")
    return problems


def validate(segments, *, duration=None):
    if duration is not None:
        previous = 0
        for a, b, value in segments:
            if (
                not math.isfinite(a + b)
                or a < previous
                or round((b - a) * 1000) < 40
                or b > duration + 0.002
                or not value.strip()
            ):
                raise UnclearSpeech(
                    "Hindi speech contains invalid or overlapping timings."
                )
            previous = b
    text = " ".join(s[2] for s in segments)
    problems = issues(text)
    if (
        text
        and sum(c.isalpha() for c in text) > 80
        and sum("\u0900" <= c <= "\u097f" and c.isalpha() for c in text)
        < 0.40 * sum(c.isalpha() for c in text)
    ):
        problems.append("unexpected language")
    if problems:
        raise UnclearSpeech(
            "Hindi transcription failed the quality check ("
            + ", ".join(problems)
            + ")."
        )


def windows(audio):
    """Partition the recording at quiet points, retaining every sample, even between VAD hits."""
    import numpy as np

    start = 0
    while len(audio) - start > 27 * RATE:
        # Prefer a pause close to 22 seconds, including a margin either side of the cut.
        lo = start + 17 * RATE
        samples = audio[lo : lo + 9 * RATE].reshape(-1, RATE // 50)
        energy = (samples**2).mean(axis=1)
        smooth = np.convolve(energy, np.ones(9) / 9, mode="valid")
        penalty = np.abs(np.arange(len(smooth)) + 4 - 250) / 250
        cut = int(np.argmin(np.log10(smooth + 1e-7) + 0.5 * penalty)) + 4
        end = lo + cut * (RATE // 50)
        yield start, end
        start = end
    if len(audio) > start:
        yield start, len(audio)


def phrases(segment):
    """Keep sentence and word boundaries for the editor, without losing the original text."""
    words = segment.words or []
    if not words or "".join(w.word for w in words).strip() != segment.text.strip():
        return [(segment.start, segment.end, segment.text.strip())]
    rows = []
    start = words[0].start
    text = ""
    for i, w in enumerate(words):
        text += w.word
        boundary = i == len(words) - 1 or words[i + 1].word.startswith(" ")
        if (
            boundary
            and w.end - start >= 0.15
            and (
                w.end - start >= 7
                or text.rstrip().endswith(("।", "?", "!", "."))
                or (i + 1 < len(words) and words[i + 1].start - w.end >= 0.55)
            )
        ):
            rows.append((start, w.end, text.strip()))
            text = ""
            if i + 1 < len(words):
                start = words[i + 1].start
    if text.strip():
        if rows and words[-1].end - start < 0.15:
            a, b, previous = rows[-1]
            rows[-1] = (a, max(b, words[-1].end), previous + " " + text.strip())
        else:
            rows.append((start, words[-1].end, text.strip()))
    return rows


def decode(model, samples, offset, beam):
    # With one temperature the decoder cannot trade coherent Hindi for a less
    # compressible random guess. Each window starts without the preceding text.
    result, _ = model.transcribe(
        samples,
        language="hi",
        task="transcribe",
        temperature=0.0,
        compression_ratio_threshold=None,
        condition_on_previous_text=False,
        beam_size=beam,
        no_repeat_ngram_size=6 if beam >= 4 else 0,
        vad_filter=False,
        word_timestamps=True,
    )
    segments = list(result)
    text = " ".join(s.text for s in segments).strip()
    flags = issues(text)
    if any(s.avg_logprob < -0.85 for s in segments):
        flags.append("low confidence")
    if any(len(s.tokens) >= 445 for s in segments):
        flags.append("token limit")
    rows = []
    duration = len(samples) / RATE
    for seg in segments:
        for start, end, phrase in phrases(seg):
            if not phrase:
                continue
            a = round(offset + max(0, start), 3)
            b = round(offset + min(duration, end), 3)
            if (
                not math.isfinite(a + b)
                or round((b - a) * 1000) < 40
                or (rows and a < rows[-1][1])
            ):
                flags.append("invalid timings")
                continue
            rows.append([a, b, phrase])
    return rows, flags


def missing_speech(rows, speech, offset, duration):
    """Spot skipped speech and stretched fragments without penalizing silent pauses."""

    def voiced(a, b):
        return sum(max(0, min(b, y) - max(a, x)) for x, y in intervals)

    intervals = [
        (offset + hit["start"] / RATE, offset + hit["end"] / RATE) for hit in speech
    ]
    previous = offset
    for start, end, text in rows:
        if start - previous > 3 and voiced(previous, start) > 2.8:
            return True
        if end - start >= 4 and voiced(start, end) > max(3, 1.3 * len(text.split())):
            return True
        previous = end
    return (
        offset + duration - previous > 3 and voiced(previous, offset + duration) > 2.8
    )


def recognize(model, audio, workers=3, *, gaps=None, verified=None):
    """Strict by default. Only selection may supply a list of windows to exclude."""
    import numpy as np
    from faster_whisper.vad import get_speech_timestamps

    spans = list(windows(audio))
    previous = {}
    if verified:
        validate(verified, duration=len(audio) / RATE)
        # Only reuse entire accepted windows on the same audio boundaries.
        # Empty windows and gaps go through the full recognition and VAD checks.
        i = 0
        for bounds in spans:
            start, end = bounds
            block = []
            while i < len(verified) and verified[i][0] < end / RATE:
                block.append(verified[i])
                i += 1
            if block and block[0][0] >= start / RATE and block[-1][1] <= end / RATE:
                previous[bounds] = block

    def piece(bounds):
        start, end = bounds
        chunk = audio[start:end]
        if np.max(np.abs(chunk)) < 0.002:
            return []
        speech = get_speech_timestamps(
            chunk, min_silence_duration_ms=400, speech_pad_ms=80
        )
        if not speech:
            return []
        if bounds in previous and not missing_speech(
            previous[bounds], speech, start / RATE, len(chunk) / RATE
        ):
            return previous[bounds]
        for beam in ((2,) if gaps is not None else (2, 4)):
            rows, flags = decode(model, chunk, start / RATE, beam)
            if (
                rows
                and not flags
                and not missing_speech(rows, speech, start / RATE, len(chunk) / RATE)
            ):
                return rows
        if gaps is not None:
            # Full decoding retries belong to the indexer. Never join the audio
            # on either side of this interval into a single selected passage.
            raise UnclearSpeech("Unverified selection window.")
        if len(chunk) > 8 * RATE:
            # A different boundary helps with truncated UTF-8 and runaway repetition.
            split = (start + end) // 2
            return piece((start, split)) + piece((split, end))
        if flags or not rows:
            detail = ", ".join(flags) or "no words"
            raise UnclearSpeech(
                f"Hindi speech needs review near {start / RATE:.1f}s ({detail})."
            )
        # Slow speech alone is not proof of a bad transcription in a short excerpt.
        return rows

    def selection(bounds):
        try:
            return piece(bounds)
        except UnclearSpeech:
            if gaps is None:
                raise
            return None

    output = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for (start, end), rows in zip(spans, pool.map(selection, spans)):
            if rows is None:
                gaps.append([start / RATE, end / RATE])
            else:
                output.extend(rows)
    validate(output, duration=len(audio) / RATE)
    return output
