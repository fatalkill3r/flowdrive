"""Speech recognition and passage selection shared by both reel workers."""

import fcntl
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import traceback
import unicodedata
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(os.getenv("REEL_STUDIO_ROOT", "/opt/siddhachakra/reel-studio"))
sys.path.insert(0, str(ROOT))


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


def silent(wav):
    import wave

    import numpy as np

    with wave.open(str(wav), "rb") as audio:
        while block := audio.readframes(65536):
            samples = np.frombuffer(block, dtype="<i2")
            if samples.max() > 8 or samples.min() < -8:
                return False
    return True


def transcript(cache, media, language="hi"):
    dest = cache / "transcript.json"
    if dest.exists():
        return json.loads(dest.read_text())
    segments = []
    for p in cache.glob("*.json3"):
        for e in json.loads(p.read_text()).get("events", []):
            tx = "".join(s.get("utf8", "") for s in e.get("segs", [])).strip()
            if tx:
                segments.append(
                    [
                        round(e["tStartMs"] / 1000, 2),
                        round((e["tStartMs"] + e.get("dDurationMs", 0)) / 1000, 2),
                        tx,
                    ]
                )
        if segments:
            break
    if not segments:
        wav = cache / "speech.wav"
        try:
            run("/usr/bin/ffmpeg", "-nostdin", "-y", "-v", "error", "-i", media, "-ar", 16000, "-ac", 1, wav)
            if silent(wav):
                raise NoSpeech("No speech detected in the source audio.")
            run(
                ROOT / "vendor/build/bin/whisper-cli",
                "-m",
                ROOT / "model/turbo.bin",
                "-f",
                wav,
                "-l",
                language,
                "-oj",
                "-of",
                cache / "gpu",
                "-t",
                4,
                "-bs",
                1,
                "-bo",
                1,
            )
            segments = [
                [s["offsets"]["from"] / 1000, s["offsets"]["to"] / 1000, s["text"].strip()]
                for s in json.loads((cache / "gpu.json").read_text())["transcription"]
                if s["text"].strip()
            ]
        except (OSError, ValueError, subprocess.SubprocessError):
            traceback.print_exc()
        finally:
            wav.unlink(missing_ok=True)
    if not segments:
        from faster_whisper import WhisperModel

        model = WhisperModel(str(ROOT / "model"), device="cpu", compute_type="int8", cpu_threads=8)
        ss, _ = model.transcribe(
            str(media), language=None if language == "auto" else language, beam_size=1, vad_filter=True
        )
        segments = [[round(s.start, 2), round(s.end, 2), s.text.strip()] for s in ss]
    if not segments:
        raise ValueError("No speech detected.")
    save(dest, segments)
    return segments


def words(text):
    value = unicodedata.normalize("NFC", text).casefold()
    return "".join(c if unicodedata.category(c)[0] in "LNM" else " " for c in value).split()


def object_schema(properties):
    return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)


class HindiTitleError(ValueError):
    """A proposed cut has insufficient Hindi text or an unverified title."""


def hindi_reel_title(title, excerpt):
    """Verify generated titles for channel uploads explicitly configured as Hindi."""
    def mostly_devanagari(value):
        letters = [c for c in value if c.isalpha()]
        return sum("\u0900" <= c <= "\u097f" for c in letters) > len(letters) / 2

    if not any("\u0900" <= c <= "\u097f" and c.isalpha() for c in excerpt):
        raise HindiTitleError("The selected passage has no Hindi transcript. Check the source before publishing.")
    if mostly_devanagari(title):
        return title
    answer = ask(
        "Write one short, specific Hindi reel title in Devanagari for this spoken passage. "
        "Use only what the speaker says.\n" + excerpt,
        object_schema({"title": {"type": "string", "minLength": 1, "maxLength": 70}}),
    )["title"].strip()
    if not mostly_devanagari(answer):
        raise HindiTitleError("A Hindi reel title could not be verified. Retry the batch before publishing.")
    return answer


def ask(prompt, schema, *, timeout=900):
    # Constrain generation at the model endpoint; generic JSON mode permits unbounded extra fields.
    for budget in (1400, 2400):
        body = json.dumps(
            dict(
                model="Qwen3-30B-A3B-Q4_K_M",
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
                "http://127.0.0.1:8081/v1/chat/completions",
                data=body,
                headers={"Content-Type": "application/json"},
            ),
            timeout=timeout,
        ) as r:
            choice = json.load(r)["choices"][0]
        if choice.get("finish_reason") != "length":
            try:
                return json.loads(choice["message"]["content"])
            except json.JSONDecodeError:
                pass
    raise ValueError(
        "Passage selection returned an incomplete response twice. The recording and transcript are saved."
    )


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
        "about that topic. All excerpts can be unrelated. A passing association, a greeting, or "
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
