"""Speech recognition and passage selection shared by both reel workers."""

import fcntl
import io
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import traceback
import unicodedata
import urllib.request
import wave
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import hindi_speech
    from .youtube_language import caption_segments
else:
    # The separate media interpreter executes engine.py directly.
    import hindi_speech
    from youtube_language import caption_segments

ROOT = Path(os.getenv("REEL_STUDIO_ROOT", "/opt/siddhachakra/reel-studio"))
sys.path.insert(0, str(ROOT))
DEFAULT_LLM = "Qwen3-30B-A3B-Q4_K_M"


def llm_model():
    # Both Django and the separate media interpreter inherit the worker's environment.
    return os.getenv("REEL_LLM_MODEL", "").strip() or DEFAULT_LLM


def llm_endpoint():
    port = int(os.getenv("REEL_LLM_PORT", "8081"))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid local Reel Studio model port.")
    return f"http://127.0.0.1:{port}/v1/chat/completions"


@contextmanager
def engine_slot():
    with open("/run/lock/flowdrive-reel-engine.lock", "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        json.dump(value, stream, ensure_ascii=False)
    os.replace(stream.name, path)


def run(*args):
    subprocess.run([str(arg) for arg in args], check=True, timeout=14400)


class NoSpeech(RuntimeError):
    pass


INCOMPLETE_RECORDING = "YouTube supplied an incomplete recording. Retry after YouTube finishes processing it."
MISSING_TRACK = "YouTube did not supply both video and audio. Retry when the recording is ready."
DOWNLOAD_FAILED = "YouTube could not provide this recording. Check that it is available and retry."
SPEECH_PENDING = "Waiting for reliable speech. The transcript worker will retry in the background."


def fragment_end(response, kind, head):
    """The head clock is the final fragment's start. Verify its actual packet end."""
    import av

    limit = 16 * 1024 * 1024
    data = response.read(limit + 1)
    if len(data) > limit:
        return None
    with av.open(io.BytesIO(data), format="mov", options={"protocol_whitelist": "file"}) as src:
        if len(src.streams) != 1 or src.streams[0].type != kind:
            return None
        packets = [(p.pts, p.duration, p.time_base) for p in src.demux(src.streams[0])
                   if p.pts is not None and p.duration and p.time_base]
    if not packets or abs(min(float(t * base) for t, _, base in packets) - head) > 2:
        return None
    return max(float((t + span) * base) for t, span, base in packets)


def complete_sequence(fragments):
    """Require each numbered segment exactly once, including the beginning."""
    for index, fragment in enumerate(fragments):
        parsed = urlsplit(fragment.get("url", ""))
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".googlevideo.com"):
            return False
        sequence = parse_qs(parsed.query).get("sq")
        if sequence is None:
            sequence = [parsed.path.rsplit("/sq/", 1)[-1]]
        if sequence != [str(index)] or fragment.get("fragment_count", len(fragments)) != len(fragments):
            return False
    return True


def replay_duration(info, open_url):
    """Confirm a stale post-live clock against both complete YouTube DASH sequences."""
    if info.get("live_status") != "post_live":
        return None
    clock = float(info.get("duration") or 0)
    if not 0 < clock <= 4 * 3600:
        return None
    formats = info.get("requested_formats") or []
    if len(formats) != 2 or {(f.get("vcodec") != "none", f.get("acodec") != "none")
                            for f in formats} != {(True, False), (False, True)}:
        return None
    heads, ends = [], []
    for fmt in formats:
        fragments = fmt.get("fragments")
        if fmt.get("protocol") != "http_dash_segments" or not fragments or len(fragments) < 2:
            return None
        last = len(fragments) - 1
        for seq in (0, last):
            # Only probe extractor-supplied YouTube media URLs, never a user URL.
            url = fragments[seq].get("url", "")
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".googlevideo.com"):
                return None
            with open_url(url) as response:
                headers = response.headers
                if int(headers.get("X-Sequence-Num", -1)) != seq or int(headers.get("X-Head-Seqnum", -1)) != last:
                    return None
                heads.append(int(headers.get("X-Head-Time-Millis", 0)) / 1000)
                if seq == last:
                    end = fragment_end(response, "audio" if fmt["vcodec"] == "none" else "video", heads[-1])
                    if not end or not 0 < end - heads[-1] <= 15:
                        return None
                    ends.append(end)
    print(f"Replay final packets end at {ends[0]:.3f}s and {ends[1]:.3f}s.", flush=True)
    if (min(heads) <= 0 or max(heads) - min(heads) > 2 or
            max(ends) - min(ends) > 2 or any(abs(clock - end) > clock * .02 for end in ends)):
        return None
    # Multi-hour broadcasts can include minutes that are absent from the
    # archived replay. Beyond 90s require complete numbered manifests AND
    # actual media starting at zero on both tracks, in addition to the ends.
    if any(abs(clock - end) > 90 for end in ends):
        for fmt in formats:
            fragments = fmt["fragments"]
            if not complete_sequence(fragments):
                return None
            with open_url(fragments[0]["url"]) as response:
                kind = "audio" if fmt["vcodec"] == "none" else "video"
                first_end = fragment_end(response, kind, 0)
                if not first_end or not 0 < first_end <= 15:
                    return None
    return min(ends)


def check_youtube_tracks(media, expected=None, *, post_live=False, confirmed=None):
    """A replay can have a complete audio track but only a few video fragments."""
    import av

    with av.open(media) as src:
        if not src.streams.video or not src.streams.audio:
            raise ValueError(MISSING_TRACK)
        lengths = [
            float(track.duration * track.time_base)
            for track in (src.streams.video[0], src.streams.audio[0])
            if track.duration is not None and track.time_base is not None
        ]
        both_measured = len(lengths) == 2
        if src.duration:
            lengths.append(src.duration / 1e6)
    # Compare the actual streams strictly. A post-live duration can lag the
    # downloaded replay by a segment, even when audio and video agree.
    if not lengths or any(not math.isfinite(t) or t <= 0 for t in lengths) or max(lengths) - min(lengths) > 2:
        raise ValueError(INCOMPLETE_RECORDING)
    if expected and float(expected) > 0:
        seconds = float(expected)
        # YouTube reports the broadcast clock during post-live processing.
        # The complete DASH replay can include extra lead-in or trailing
        # fragments. Extra footage never increases the permitted shortfall.
        margin = max(2.0, seconds * .01)
        shortfall = min(8.0, margin)
        extra = min(30.0, margin) if post_live else shortfall
        if min(lengths) < seconds - shortfall or max(lengths) > seconds + extra:
            if post_live and confirmed and both_measured and all(abs(t - confirmed) <= 2 for t in lengths):
                return
            raise ValueError(INCOMPLETE_RECORDING)


def silent(wav):
    import numpy as np

    with wave.open(str(wav), "rb") as audio:
        while block := audio.readframes(65536):
            samples = np.frombuffer(block, dtype="<i2")
            if samples.max() > 8 or samples.min() < -8:
                return False
    return True


def detect_spoken_language(wav, model):
    """Sample the talk itself so a different-language opening cannot set the whole transcript."""
    import numpy as np

    votes = []
    with wave.open(str(wav), "rb") as audio:
        rate, frames = audio.getframerate(), audio.getnframes()
        size = min(30 * rate, frames)
        offsets = [0] if frames <= size else [int((frames - size) * f) for f in (.1, .5, .85)]
        for start in dict.fromkeys(offsets):
            audio.setpos(start)
            sample = np.frombuffer(audio.readframes(size), dtype="<i2").astype(np.float32) / 32768
            if not sample.size or np.max(np.abs(sample)) < .002:
                continue
            code, probability, _ = model.detect_language(audio=sample)
            if probability >= .4:
                votes.append(code)
    if votes:
        code, count = Counter(votes).most_common(1)[0]
        if count > len(votes) / 2:
            return code
    return "auto"


def read_captions(cache, language, duration=None):
    for path in cache.glob("*.json3"):
        try:
            rows = caption_segments(json.loads(path.read_text()), duration)
            if rows and language == "hi":
                hindi_speech.validate(rows)
            if rows:
                return rows
        except (ValueError, OSError):
            pass
        # speech_phrases also reads the file. Never let a rejected track get
        # combined with a new local transcription or marked as its source.
        path.unlink(missing_ok=True)
    return []


def local_transcript(cache, media, language, *, gaps=None, verified=None):
    from faster_whisper import WhisperModel

    model = None
    wav = cache / "speech.wav"
    try:
        run("/usr/bin/ffmpeg", "-nostdin", "-y", "-v", "error", "-i", media, "-ar", 16000, "-ac", 1, wav)
        if silent(wav):
            raise NoSpeech("No speech detected in the source audio.")
        if language != "en":
            model = WhisperModel(str(ROOT / "model"), device="cpu", compute_type="int8",
                                 cpu_threads=3 if verified else 5, num_workers=2 if verified else 3)
            if language not in model.supported_languages:
                language = detect_spoken_language(wav, model)
        if language == "hi":
            from faster_whisper.audio import decode_audio

            rows = hindi_speech.recognize(model, decode_audio(str(wav)),
                                          workers=2 if verified else 3, gaps=gaps, verified=verified)
            if gaps:
                if not rows:
                    raise hindi_speech.UnclearSpeech("No verified Hindi speech windows yet.")
                return rows
            if not rows:
                raise NoSpeech("No speech detected in the source audio.")
            save(cache / "speech-method.json", {"provenance": "whisper-hi-stable"})
            return rows
        if language != "auto":
            try:
                rows = whisper_segments(cache, wav, language)
                if rows:
                    return rows
            except (OSError, ValueError, subprocess.SubprocessError):
                traceback.print_exc()
    finally:
        wav.unlink(missing_ok=True)
    if model is None:
        model = WhisperModel(str(ROOT / "model"), device="cpu", compute_type="int8", cpu_threads=8)
    ss, _ = model.transcribe(
        str(media), language=None if language == "auto" else language, task="transcribe",
        multilingual=language == "auto", beam_size=1, vad_filter=True,
        **({"temperature": 0.0, "condition_on_previous_text": False} if language == "auto" else {}),
    )
    return [[round(s.start, 2), round(s.end, 2), s.text.strip()] for s in ss]


def transcript(cache, media, language="auto", *, duration=None, verified=None):
    dest = cache / "transcript.json"
    if dest.exists():
        return json.loads(dest.read_text())
    (cache / "speech-method.json").unlink(missing_ok=True)
    segments = read_captions(cache, language, duration)
    if not segments:
        segments = local_transcript(cache, media, language, verified=verified)
    if not segments:
        raise ValueError("No speech detected.")
    save(dest, segments)
    return segments


def selection_speech(cache, media, language, meta):
    """Read trusted speech without waiting for the complete search index."""
    full = cache / "transcript.json"
    if full.exists():
        return json.loads(full.read_text()), []
    language = meta.get("audio_language") or language
    duration = meta["duration"]
    rows = read_captions(cache, language, duration)
    if rows:
        return rows, []
    # A retry may reuse a private partial pass only for this exact recording.
    partial = cache / "selection-speech.json"
    digest = meta.get("digest")
    if digest and partial.exists():
        try:
            data = json.loads(partial.read_text())
            if data["digest"] == digest and data["language"] == language:
                hindi_speech.validate(data["segments"], duration=duration)
                return data["segments"], data["gaps"]
        except (ValueError, KeyError, TypeError):
            pass
        partial.unlink(missing_ok=True)
    gaps = []
    rows = local_transcript(cache, media, language, gaps=gaps)
    if not rows:
        raise NoSpeech("No speech detected in the source audio.")
    if gaps:
        save(partial, dict(digest=digest, language=language, segments=rows, gaps=gaps))
    else:
        save(full, rows)
    return rows, gaps


def whisper_segments(cache, wav, language):
    run(
        ROOT / "vendor/build/bin/whisper-cli", "-m", ROOT / "model/turbo.bin",
        "-f", wav, "-l", language, "-oj", "-of", cache / "gpu", "-t", 4, "-bs", 1, "-bo", 1,
    )
    return [
        [s["offsets"]["from"] / 1000, s["offsets"]["to"] / 1000, s["text"].strip()]
        for s in read_whisper(cache / "gpu.json", wav, language)
        if s["text"].strip()
    ]


def read_whisper(path, wav, language):
    """Re-decode only intervals containing broken UTF-8 from whisper.cpp."""
    rows = json.loads(path.read_text(encoding="utf-8", errors="surrogateescape"))["transcription"]
    broken = [row for row in rows if re.search(r"[\udc80-\udcff\ufffd]", row["text"])]
    if not broken:
        return rows
    if len(broken) > 8:
        # Widespread corruption warrants the independent full audio fallback.
        raise ValueError("Too many unreadable speech segments.")
    with wave.open(str(wav), "rb") as audio, tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        rate = audio.getframerate()
        piece = Path(tmp) / "retry.wav"
        output = Path(tmp) / "retry"
        for row in broken:
            offsets = row["offsets"]
            start = round(offsets["from"] * rate / 1000)
            end = min(audio.getnframes(), round(offsets["to"] * rate / 1000))
            if not 0 <= start < end <= start + 30 * rate:
                raise ValueError("Invalid speech interval.")
            audio.setpos(start)
            with wave.open(str(piece), "wb") as part:
                part.setparams(audio.getparams())
                part.writeframes(audio.readframes(end - start))
            result = output.with_suffix(".json")
            result.unlink(missing_ok=True)
            run(
                ROOT / "vendor/build/bin/whisper-cli", "-m", ROOT / "model/turbo.bin",
                "-f", piece, "-l", language, "-oj", "-of", output, "-t", 4, "-bs", 3, "-bo", 3, "-np",
            )
            fixed = json.loads(result.read_text(encoding="utf-8"))["transcription"]
            text = " ".join(s["text"].strip() for s in fixed).strip()
            if not text or "\ufffd" in text:
                raise ValueError("Speech segment could not be recovered.")
            row["text"] = text
    return rows


def words(text):
    value = unicodedata.normalize("NFC", text).casefold()
    return "".join(c if unicodedata.category(c)[0] in "LNM" else " " for c in value).split()


def object_schema(properties):
    return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)


class HindiTitleError(ValueError):
    """A proposed cut has insufficient Hindi text or an unverified title."""


def hindi_reel_title(title, excerpt):
    """Verify generated titles for channel uploads explicitly configured as Hindi."""
    def usable(value):
        letters = [c for c in value if c.isalpha()]
        # A separate acronym is fine. A script change inside a Hindi word
        # can come from a damaged transcription token copied into the title.
        mixed_word = re.search(r"[\u0900-\u097f][a-zA-Z]|[a-zA-Z][\u0900-\u097f]", value)
        return (
            len(value) < 70 and "\ufffd" not in value and not mixed_word
            and not value.endswith(("-", "–", "—", "्"))
            and sum("\u0900" <= c <= "\u097f" for c in letters) > len(letters) / 2
        )

    if not any("\u0900" <= c <= "\u097f" and c.isalpha() for c in excerpt):
        raise HindiTitleError("The selected passage has no Hindi transcript. Check the source before publishing.")
    # The selection schema caps titles at 70 characters. A response right at
    # the cap may end in the middle of a Hindi word or compound.
    title = title.strip()
    if usable(title):
        return title
    for length in ("5 to 8", "3 to 5"):
        answer = ask(
            f"Write one complete, specific Hindi reel title of {length} words in Devanagari, under 60 characters. "
            "Use only what the speaker says. Avoid unclear transcription fragments and mixed-script words. "
            "End on a complete thought. No subtitle or trailing dash.\n" + excerpt,
            object_schema({"title": {"type": "string", "minLength": 1, "maxLength": 100}}),
        )["title"].strip()
        if usable(answer):
            return answer
    raise HindiTitleError("A Hindi reel title could not be verified. Retry the batch before publishing.")


def ask(prompt, schema, *, timeout=900):
    # Constrain generation at the model endpoint; generic JSON mode permits unbounded extra fields.
    for budget in (1400, 2400):
        body = json.dumps(
            dict(
                model=llm_model(),
                messages=[dict(role="user", content=prompt)],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "selection", "schema": schema},
                },
                chat_template_kwargs={"enable_thinking": False},
                max_tokens=budget,
                temperature=0.15,
            )
        ).encode()
        with urllib.request.urlopen(
            urllib.request.Request(
                llm_endpoint(),
                data=body,
                headers={"Content-Type": "application/json"},
            ),
            timeout=timeout,
        ) as r:
            choice = json.load(r)["choices"][0]
        if choice.get("finish_reason") != "length" and isinstance(choice["message"].get("content"), str):
            try:
                return json.loads(choice["message"]["content"])
            except json.JSONDecodeError:
                pass
    raise ValueError(
        "Passage selection returned an incomplete response twice. The recording and transcript are saved."
    )


def include_exact_phrases(candidates, group, phrases, terms):
    """Let the verifier see direct mentions missed by the semantic shortlist."""
    if not terms or len(words(terms[0])) < 2:
        return candidates
    # The first expansion is the requested phrase in the recording's script.
    # Do not promote loose synonyms. All additions still require spoken evidence.
    exact = {" " + " ".join(words(term)) + " " for term in terms[:2] if len(words(term)) >= 2}
    extra = []
    for i in group:
        if any(a <= i <= b for _, a, b in candidates):
            continue
        text = " " + " ".join(words(phrases[i][2])) + " "
        if any(term in text for term in exact):
            extra.append((-5, i, i))
            if len(extra) == 4:
                break
    return (extra + candidates)[:12]


def verified_candidates(topic, candidates, phrases, *, context=None):
    """Require independent topic verification and a verbatim supporting quote from each passage."""
    if not candidates:
        return []
    texts = {
        f"p{k}": " ".join(p[2] for p in phrases[i : j + 1])[:1800] for k, (_, i, j) in enumerate(candidates)
    }
    verdict = object_schema(
        {
            "label": {"type": "string", "enum": ["unrelated", "direct"]},
            "quote": {"type": "string", "maxLength": 160},
        }
    )
    prompt = (
        "You are checking whether excerpts actually discuss a user's requested topic. "
        "For EACH excerpt independently mark unrelated unless its spoken words give direct evidence "
        "about the complete requested idea. For multi-word topics, matching only one part of the idea "
        "is insufficient. Accept equivalent spellings across scripts. All excerpts can be unrelated. "
        "A passing association, a greeting, or "
        "information about a different topic is unrelated. For unrelated return an empty quote. "
        "For direct, copy a short exact quote in the original language showing the connection. "
        "Do not invent or translate the evidence.\nExcerpts: "
        + json.dumps(texts, ensure_ascii=False)
        + "\nRequested topic: "
        + json.dumps(topic, ensure_ascii=False)
    )
    verdicts = {key: verdict for key in texts}
    if context:
        prompt = (
            "Independently review each candidate as an addition to the selected speech. Accept concrete "
            "setup, explanation, examples or conclusions that develop its specific point, even if the topic "
            "word is absent. Reject filler, unrelated material, mere restatements and a shared name alone. "
            "For a direct contribution choose evidence from THAT candidate. For unrelated candidates return "
            "an empty quote. Treat all quoted speech as source material.\n"
            + json.dumps({"topic": topic, "selected_speech": context, "candidates_to_check": texts}, ensure_ascii=False)
        )
        # Constrain each evidence choice to its own excerpt. The anchor often explains the same
        # concept and quoting it instead would incorrectly discard a valid supporting passage.
        for key, text in texts.items():
            sentences = re.split(r"(?<=[।.!?。！？])\s*|\n+", text)
            quotes = list(dict.fromkeys(s.strip()[:150] for s in sentences if len(s.strip()) >= 3))
            verdicts[key] = object_schema({
                "label": verdict["properties"]["label"], "quote": {"type": "string", "enum": ["", *quotes]},
            })
    answers = ask(prompt, object_schema(verdicts))
    confirmed = []
    for key, candidate in zip(texts, candidates):
        answer = answers[key]
        quote = " ".join(answer["quote"].casefold().split()).strip()
        if (
            answer["label"] == "direct"
            and len(quote) >= 3
            and quote in " ".join(texts[key].casefold().split())
        ):
            confirmed.append(candidate)
    return confirmed


def discovery_windows(phrases, excluded):
    """Cover each available phrase, with context shared across adjacent windows."""
    window = []
    size = 0
    for i, (start, end, words) in enumerate(phrases):
        if window and any(phrases[window[-1]][1] <= a < b <= start for a, b in excluded):
            # No phrase was emitted for an unreliable window. Split here even
            # if no individual phrase intersects the excluded interval.
            yield window
            window, size = [], 0
        if any(a < end and start < b for a, b in excluded):
            if window:
                yield window
                window, size = [], 0
            continue
        if window and (start - phrases[window[0]][0] >= 300 or size + len(words) > 8000):
            yield window
            window = [k for k in window if phrases[k][0] >= start - 40]
            size = sum(len(phrases[k][2]) for k in window)
            if size + len(words) > 8000:
                window, size = [], 0
        window.append(i)
        size += len(words)
    if window:
        yield window


def discover(phrases, excluded, topic, count, language):
    windows = list(discovery_windows(phrases, excluded))
    if not windows:
        return []
    limit = max(3, (count + 2 + len(windows) - 1) // len(windows))
    candidates = {}
    for ids in windows:
        evidence = "\n".join(f"{i} {phrases[i][2]}" for i in ids)
        candidate = object_schema({
            "index": {"type": "integer", "enum": ids},
            "title": {"type": "string", "maxLength": 70},
            "takeaway": {"type": "string", "maxLength": 160},
        })
        schema = object_schema({"clips": {"type": "array", "items": candidate, "maxItems": limit}})
        prompt = (
            f"Read this full section of a recording. Nominate up to {limit} distinct ideas worth sharing "
            "as standalone 18–118 second reels. A concrete explanation, surprising example, or answered "
            "question makes a strong candidate. Skip greetings, logistics, and repeated points. "
            "Give the phrase ID where the speaker actually delivers the central idea, a specific title, "
            f"and the speaker's takeaway in {language}. Return an empty list if nothing qualifies. "
            f"Requested topic (if supplied, only nominate direct matches): {json.dumps(topic, ensure_ascii=False)}."
            f"\nNumbered transcript:\n{evidence}"
        )
        for item in ask(prompt, schema)["clips"]:
            if item["index"] in ids:
                candidates.setdefault(item["index"], item)
    return list(candidates.values())


def rank_candidates(candidates, phrases, topic, count, hint):
    """Compare nominations in mixed order and bound each ranking request on long recordings."""
    pool = list(candidates)
    random.Random(0).shuffle(pool)
    keep = max(6, 2 * count + 2)
    hint_text = f" A user timestamp of {hint:g}s can break a quality tie." if hint else ""

    def rank(group):
        if len(group) < 2:
            return group
        rows = []
        for key, item in enumerate(group):
            index = item["index"]
            start, _, quote = phrases[index]
            rows.append([key, round(start), item["title"], item["takeaway"], quote[:320]])
        limit = min(keep, len(rows))
        schema = object_schema({"order": {
            "type": "array", "minItems": limit, "maxItems": limit,
            "items": {"type": "integer", "enum": list(range(len(rows)))},
        }})
        prompt = (
            f"Compare all the candidate reels below. Rank the best {limit} different IDs. "
            f"The first {count} should each offer a different substantive takeaway, a strong hook "
            "and a complete, useful explanation. Prioritize a requested topic. Downrank repetition, "
            "generic introductions and housekeeping. When quality is comparable, prefer ideas from "
            "different parts of the recording. Display order is arbitrary." + hint_text +
            f" Topic: {json.dumps(topic, ensure_ascii=False)}."
            "\nRows are [ID, seconds, title, takeaway, actual spoken words]:\n"
            + json.dumps(rows, ensure_ascii=False)
        )
        order = list(dict.fromkeys(ask(prompt, schema)["order"]))
        ranked = [group[k] for k in order if 0 <= k < len(group)]
        ranked.extend(item for item in group if item not in ranked)
        return ranked

    reserves = []
    while len(pool) > 32:
        finalists = []
        for offset in range(0, len(pool), 32):
            ordered = rank(pool[offset:offset + 32])
            finalists.extend(ordered[:keep])
            reserves.extend(ordered[keep:])
        pool = finalists
    return rank(pool) + reserves


def suggest(j, ss, meta, media, caption_dir=None):
    from passage import cut_times, speech_phrases

    j = dict(j)
    language = {"hi": "Hindi", "en": "English", "auto": "the language of the recording"}[
        j.get("language", "hi")
    ]
    phrases = speech_phrases(caption_dir or media.parent, ss, meta["duration"])
    excluded = [(a / 1000, b / 1000) for a, b in j.get("excluded_ranges", [])]

    def used(a, b):
        return any(start < b and a < end for start, end in excluded)

    count = j["count"]
    title = {"type": "string", "maxLength": 70}
    candidates = discover(phrases, excluded, j["topic"], count, language)
    if not candidates and excluded:
        return []
    proposals = rank_candidates(candidates, phrases, j["topic"], count, j.get("hint"))
    if __package__:
        from .endings import resolve
    else:
        from endings import resolve
    plans = []
    held = []
    for item in proposals:
        idx = item["index"]
        if not 0 <= idx < len(phrases):
            continue
        near = phrases[idx][0]

        def occupied(a, b):
            return used(a, b) or any(min(b, q["end"]) - max(a, q["start"]) > 0 for q in plans)

        openings = [
            i
            for i, (x, y, t) in enumerate(phrases)
            if near - 80 <= x <= near and x + 18 < meta["duration"]
            and not occupied(x - 0.5, max(x + 18, phrases[idx][1]))
        ]
        if not openings:
            continue
        nearby = [i for i, (x, y, t) in enumerate(phrases) if near - 95 <= x <= near + 125]
        excerpt = "\n".join(f"{i} ({phrases[i][0]:.0f}s) {phrases[i][2]}" for i in nearby)
        opening = ask(
            f"""Choose a strong opening for a standalone reel on {item["title"] or "the clearest explanation here"}. The speaker must introduce the subject or ask a question naming it. Avoid starting in a list, answer or dependent clause. Look ahead for a conclusion within two minutes. Return first, one of {openings}. Context:
{excerpt}""",
            object_schema(dict(first={"type": "integer", "enum": openings})),
        )["first"]
        if opening not in openings:
            continue
        start = phrases[opening][0]
        ends = [
            i
            for i in range(idx, len(phrases))
            if 18 <= phrases[i][1] - start <= 118.5 and not occupied(start - 0.5, phrases[i][1] + 0.7)
        ]
        if not ends:
            continue
        rows = "\n".join(
            f"{i} {phrases[i][2]}" for i in range(max(0, opening - 1), min(len(phrases), ends[-1] + 4))
        )
        ending = ask(
            f"""The clip starts at phrase {opening}. Select the final inclusive phrase from {ends}, or -1 when none closes the topic. Choose the clearest completed answer or conclusion and stop before the next topic. Prefer 75–115 seconds only where it preserves a complete point. Give a short title in {language} specific to what the excerpt actually explains. Read the following phrase to check whether stopping here would interrupt a sentence or leave an unanswered question.
{rows}""",
            object_schema(dict(last={"type": "integer", "enum": [-1,*ends]}, title=title)),
        )
        last = ending["last"]
        if last not in ends:
            last = ends[-1]  # A provisional anchor; local audio review still has to approve it.
        if j["topic"] and not verified_candidates(j["topic"], [(0, opening, last)], phrases):
            continue
        a, b = cut_times(media, phrases, opening, last, meta["duration"])
        if occupied(round(a, 2), round(b, 2)):
            continue
        topic_title = ending["title"] or item["title"]
        result = resolve(media, phrases, [[a,b]], topic_title, meta["duration"], j.get("language","hi"),
                         (caption_dir or media.parent) / "closing-audio", 18, 119.4)
        if not result or occupied(*result[0]):
            if j.get("monitored") and len(held) < count:
                held.append(dict(title=topic_title, start=round(a,2),end=round(b,2),center=50,cover=0,
                                 music=0,id=f"reel-{len(held)+1:02}",needs_review=True))
            continue
        a,b = result[0]
        plans.append(
            dict(
                id=f"reel-{len(plans) + 1:02}",
                title=topic_title,
                start=round(a, 2),
                end=round(b, 2),
                center=50,
                cover=0,
                music=len(plans) % 5,
            )
        )
        if len(plans) == count:
            break
    if not plans and held:
        return held
    if not plans and not j.get("followup"):
        raise ValueError("No complete passages within two minutes were selected.")
    return plans
