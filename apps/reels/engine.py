"""Media subprocess. Runs with the installed Studio environment, outside Gunicorn."""

from contextlib import nullcontext
from functools import partial
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

import av
import cv2
import numpy as np
from design import artwork, matrix, layout
from soundtrack import mix
from sequence import encode
from effects import geometry, timeline, edge_times, cover_time, tail_frames, output_size, render_sections
from timeline_media import overview, topic_suggestion
from pipeline import ROOT, NoSpeech, check_youtube_tracks, engine_slot, hindi_reel_title, run, save, suggest, transcript, verified_candidates
from pipeline import replay_duration, INCOMPLETE_RECORDING, selection_speech
from youtube_language import caption_language, caption_segments, native_caption_urls
from hindi_speech import UnclearSpeech, validate as validate_hindi


def progress(work, message):
    save(work / "progress.json", message)


def verify_download(path, info, dl):
    from yt_dlp.networking.exceptions import RequestError

    expected = info.get("duration")
    post_live = info.get("live_status") == "post_live"
    try:
        check_youtube_tracks(path, expected, post_live=post_live)
    except ValueError as error:
        if not post_live or str(error) != INCOMPLETE_RECORDING:
            raise
        print(f"Checking replay tracks against broadcast length {expected}s.", flush=True)
        try:
            confirmed = replay_duration(info, dl.urlopen)
        except (OSError, ValueError, KeyError, TypeError, RequestError) as probe_error:
            print(f"Replay verification failed ({type(probe_error).__name__}).", flush=True)
            confirmed = None
        if not confirmed:
            raise
        check_youtube_tracks(path, expected, post_live=True, confirmed=confirmed)
        print(f"Verified both complete DASH tracks at {confirmed:.2f}s (broadcast clock {expected}s).")
        info["duration"] = confirmed


def download(work, options):
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    video_id = options["youtube"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Invalid YouTube recording.")
    url = "https://www.youtube.com/watch?v=" + video_id
    limit = options["max_bytes"]
    post_live = False

    def check_source(info, *, incomplete=False):
        nonlocal post_live
        post_live = info.get("live_status") == "post_live"
        if info.get("live_status") in ("is_live", "is_upcoming"):
            return "Choose a completed YouTube recording."
        if (info.get("duration") or 0) > 4 * 3600:
            return "YouTube recordings must be under four hours."
        if (info.get("filesize") or 0) > limit:
            return "This recording exceeds the input size limit."

    opts = dict(
        quiet=True,
        noplaylist=True,
        cachedir=False,
        socket_timeout=30,
        retries=3,
        fragment_retries=3,
        concurrent_fragment_downloads=4,
        noprogress=True,
        skip_unavailable_fragments=False,
        overwrites=True,
        max_filesize=limit,
        match_filter=check_source,
        # yt-dlp assigns preference 10 to the uploader's original audio, including non-M4A tracks.
        format=("bv[height<=1080][vcodec^=avc1]+ba[language_preference>=10]/"
                "bv[height<=1080]+ba[language_preference>=10]/b[height<=1080][language_preference>=10]/"
                "bv[height<=1080][vcodec^=avc1]+ba/b[height<=1080]/bv[height<=1080]+ba/b"),
        format_sort=["lang", "aext:m4a"],
        merge_output_format="mp4",
        ffmpeg_location="/usr/bin",
        writethumbnail=False,
    )
    # Re-extract a post-live manifest once if a fragment URL stopped working
    # after yt-dlp exhausted its own retries. Never mix different attempts.
    for attempt in range(2):
        with tempfile.TemporaryDirectory(dir=work) as temp:
            opts["outtmpl"] = str(Path(temp) / "download.%(ext)s")
            with YoutubeDL(opts) as dl:
                try:
                    info = dl.extract_info(url, download=True)
                except DownloadError as error:
                    if attempt or not post_live or "[download] Got error: HTTP Error 403:" not in str(error):
                        raise
                    print("Replay fragment returned HTTP 403. Requesting a fresh manifest.", flush=True)
                    progress(work, "Refreshing the YouTube replay download")
                    continue
                paths = [p for p in Path(temp).glob("download.*") if p.stem == "download" and p.suffix in {".mp4", ".webm", ".mkv", ".mov", ".3gp"}]
                if not info or not paths:
                    raise ValueError("YouTube could not supply this recording within the input limits.")
                if paths[0].stat().st_size > limit:
                    raise ValueError("This recording exceeds the input size limit.")
                verify_download(paths[0], info, dl)
                source = paths[0].replace(work / paths[0].name)
                break
    youtube_metadata(work, info, options.get("language", "auto"))
    return source, info.get("title") or video_id


def youtube_metadata(work, info, requested="auto"):
    from yt_dlp import YoutubeDL
    from yt_dlp.networking.exceptions import RequestError

    # Caption availability varies independently from access to the recording.
    language = caption_language(info, requested)
    metadata = {"channel_id": info.get("channel_id"), "channel_name": info.get("channel"), "audio_language": language}
    path = work / "captions.json3"
    path.unlink(missing_ok=True)
    for url in dict.fromkeys(native_caption_urls(info, language)):
        try:
            with YoutubeDL({"quiet": True, "cachedir": False, "socket_timeout": 30}) as dl, dl.urlopen(url) as response:
                captions = json.loads(response.read(32 * 1024 * 1024))
            rows = caption_segments(captions, info.get("duration"))
            if rows:
                if language == "hi":
                    validate_hindi(rows)
                save(path, captions)
                metadata["caption_language"] = language
                break
        except (ValueError, OSError, RequestError):
            continue
    save(work / "youtube-source.json", metadata)


def check_replay_captions(work, video_id, duration, requested):
    """The live replay may have gained original captions since the media was downloaded."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return None
    try:
        with YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True, "cachedir": False,
                        "socket_timeout": 10, "retries": 0, "extractor_retries": 0}) as dl:
            info = dl.extract_info("https://www.youtube.com/watch?v=" + video_id, download=False)
        # A trimmed YouTube replay cannot supply the timeline of an older local file.
        if (info and info.get("id") == video_id and info.get("duration")
                and abs(float(info["duration"]) - duration) <= 2
                and caption_language(info, requested) == "hi"):
            youtube_metadata(work, info, requested)
            if (work / "captions.json3").is_file():
                return "hi"
    except (DownloadError, OSError, ValueError):
        pass
    return None


def browser_copy(source, target):
    formats = "mov,matroska,webm,avi,mpeg,mpegts,flv,asf,ogg"
    with av.open(source, options={"format_whitelist": formats, "protocol_whitelist": "file"}) as container:
        if not container.streams.video:
            raise ValueError("Choose a file with a video track.")
        v = container.streams.video[0]
        a = container.streams.audio[0] if container.streams.audio else None
        compatible = v.codec_context.name == "h264" and v.codec_context.pix_fmt == "yuv420p"
        probe = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-format_whitelist",
                formats,
                "-protocol_whitelist",
                "file",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream_side_data=rotation",
                "-of",
                "json",
                source,
            ],
            timeout=30,
        )
        rotation = any(
            side.get("rotation", 0)
            for track in json.loads(probe)["streams"]
            for side in track.get("side_data_list", [])
        )
        video = (
            ["-c:v", "copy"]
            if compatible and not rotation
            else [
                "-vf",
                "scale='min(1280,iw)':-2,format=yuv420p",
                "-c:v",
                "libx264",
                "-threads",
                "4",
                "-preset",
                "veryfast",
            ]
        )
        audio = ["-c:a", "copy"] if a and a.codec_context.name == "aac" else ["-c:a", "aac"]
    temp = target.with_suffix(".part.mp4")
    run(
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-format_whitelist",
        formats,
        "-protocol_whitelist",
        "file",
        "-i",
        source,
        *([] if a else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0" if a else "1:a:0",
        *([] if a else ["-shortest"]),
        *video,
        *audio,
        "-movflags",
        "+faststart",
        temp,
    )
    temp.replace(target)


def auto_center(media, plans, ratio):
    detector = cv2.CascadeClassifier(str(ROOT / "model/face.xml"))
    with av.open(media) as src:
        v = src.streams.video[0]
        width, height = v.width, v.height
        crop = min(width, height * ratio)
        if crop >= width or detector.empty():
            return
        for plan in plans:
            centers = []
            for t in (
                plan["start"],
                (plan["start"] + plan["end"]) / 2,
                max(plan["start"], plan["end"] - 0.4),
            ):
                src.seek(int(t * 1e6))
                frame = next((f for f in src.decode(video=0) if f.time is not None and f.time >= t), None)
                if frame is None:
                    continue
                gray = frame.reformat(
                    width=640, height=max(2, int(height * 640 / width)), format="gray"
                ).to_ndarray()
                faces = detector.detectMultiScale(gray, 1.1, 4, minSize=(24, 24))
                if len(faces):
                    x, _, w, _ = max(faces, key=lambda f: f[2] * f[3])
                    centers.append((x + w / 2) * width / 640)
            if centers:
                plan["center"] = round(
                    float(np.clip((np.median(centers) - crop / 2) / (width - crop) * 100, 0, 100)), 2
                )


def prepare(work, options):
    media = work / "sources/video.mp4"
    media.parent.mkdir(exist_ok=True)
    meta_path = work / "meta.json"
    if not media.exists() or not meta_path.exists():
        if options.get("cached_youtube"):
            source,title = Path(options["cached_youtube"]),options["title"]
            if options.get("known_channel"):
                save(work / "youtube-source.json", options["known_channel"])
            else:
                # Older private previews predate uploader metadata. Resolve the uploader
                # without downloading media again; offline previews can still use detection.
                from yt_dlp import YoutubeDL
                from yt_dlp.utils import DownloadError
                try:
                    with YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True,
                                    "socket_timeout": 8, "retries": 0, "extractor_retries": 0}) as dl:
                        info = dl.extract_info("https://www.youtube.com/watch?v=" + options["youtube"], download=False)
                    if info:
                        save(work / "youtube-source.json", {"channel_id": info.get("channel_id"), "channel_name": info.get("channel")})
                except DownloadError:
                    pass
        elif options["youtube"]:
            progress(work, "Fetching the YouTube recording")
            source, title = download(work, options)
        else:
            source, title = Path(options["source"]), options["title"]
        progress(work, "Preparing the source preview")
        if options.get("cached_youtube"):
            os.link(source,media)
        else:
            browser_copy(source, media)
        with av.open(media) as src:
            duration = src.duration / 1e6 if src.duration else 0
            if not math.isfinite(duration) or duration < 1:
                raise ValueError("The recording must be at least one second long.")
            v = src.streams.video[0]
            source_info = work / "youtube-source.json"
            metadata = json.loads(source_info.read_text()) if source_info.is_file() else {}
            save(meta_path, dict(metadata, title=title, duration=duration, width=v.width, height=v.height))
        if options["youtube"] and not options.get("cached_youtube"):
            source.unlink(missing_ok=True)
    meta = json.loads(meta_path.read_text())
    if options["youtube"]:
        check_youtube_tracks(media)
        with media.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if options.get("digest") and digest != options["digest"]:
            media.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise ValueError(
                "The YouTube recording has changed. Your saved timings are available, but its preview could not be restored."
            )
        meta["digest"] = digest
        save(meta_path, meta)


def initial(work, options):
    media = work / "sources/video.mp4"
    meta = json.loads((work / "meta.json").read_text())
    excluded = options.get("excluded_ranges", [])
    if options.get("followup") and meta["duration"] <= 24 and any(a < meta["duration"] * 1000 and b > 0 for a, b in excluded):
        return {"clips": []}
    progress(work, "Checking speech for complete passages")
    gaps = []
    if options.get("monitored"):
        try:
            segments, gaps = selection_speech(work, media, options["language"], meta)
        except NoSpeech:
            return {"clips": []}
        except Exception:
            # Keep a recoverable speech outage distinct from a genuinely silent recording.
            traceback.print_exc()
            return {"speech_pending": True}
        if gaps:
            options = dict(options, excluded_ranges=excluded + [
                [math.floor(a * 1000), math.ceil(b * 1000)] for a, b in gaps
            ])
            if meta["duration"] <= 24:
                return {"speech_pending": True}
    else:
        segments = transcript(work, media, options["language"])
    progress(work, "Selecting complete passages")
    if meta["duration"] <= 24:
        title = meta["title"]
        plans = [
            dict(
                id="reel-01", title=title[:100], start=0, end=meta["duration"], center=50, cover=0, music=0
            )
        ]
        from endings import resolve
        fixed = resolve(media, segments, [[0,meta["duration"]]], title, meta["duration"], options["language"],
                        work / "closing-audio", min(1,meta["duration"]),119.4)
        if fixed:
            plans[0]["start"],plans[0]["end"] = fixed[0]
        elif options.get("monitored"):
            plans[0]["needs_review"] = True
        else:
            plans = []
    else:
        plans = suggest(options, segments, meta, media, work)
    if options.get("monitored") and options.get("topic"):
        evidence = []
        for i, plan in enumerate(plans):
            ids = [k for k, (a, b, _) in enumerate(segments) if a < plan["end"] and b > plan["start"]]
            if ids:
                evidence.append((i, ids[0], ids[-1]))
        plans = [plans[i] for i, _, _ in verified_candidates(options["topic"], evidence, segments)]
    if gaps:
        plans = [p for p in plans if not any(a < p["end"] and p["start"] < b for a, b in gaps)]
        if not plans:
            return {"speech_pending": True}
    if plans:
        auto_center(media, plans, 9 / 16 if options["preset"] == "plain" else 1080 / 1360)
    for p in plans:
        p["excerpt"] = " ".join(s[2] for s in segments if s[0] < p["end"] and s[1] > p["start"])[:3500]
        if options.get("monitored") and options["language"] == "hi":
            p["title"] = hindi_reel_title(p["title"], p["excerpt"])
    return {"clips": plans}


def render_picture(media, clip, target, height, cache, width=1080, resize=None, report=None):
    from picture import analyze, shot_filter
    with av.open(media) as src:
        w, h = src.streams.video[0].width, src.streams.video[0].height
    fx = clip.get("effects", {})
    ranges = render_sections(clip["ranges"]) if clip.get("video_format") else clip["ranges"]
    if clip.get("video_format") == "original" and fx.get("zoom", 100) <= 100:
        fx = {**fx, "autoSpeaker": False}
    if fx.get("autoLight") or fx.get("autoSpeaker"):
        shots = analyze(media, ranges, cache, height, fx.get("zoom", 100), width, report)
        base = partial(shot_filter, shots, w=w, h=h, width=width, height=height, clip={**clip, "effects": fx})
    else:
        fixed = geometry(w, h, width, height, clip["center"], fx)
        base = lambda begin, end: fixed

    def framing(begin, end):
        filters = base(begin, end)
        if resize:
            filters += f",scale={resize[0]}:{resize[1]}"
        return filters
    encode(media, ranges, clip["exposure"], target, framing, fx, report)


def render_styled(media, clip, snapshot, target):
    design = snapshot["design"]
    overlay = target.with_suffix(".overlay.png")
    image = artwork(design, clip["title"])
    if snapshot.get("preview"):
        image = image.resize((360, 640))
    image.save(overlay)
    layers = "[0:v:0]setsar=1"
    if snapshot["layout"] == "classic":
        # Recover the unobstructed picture in a branded 1080x1920 Studio reel.
        layers += ",crop=1080:1250:0:270"
        if layout(design) != "framed":
            layers += ",split[fg][bg];[bg]scale=-2:1920,crop=1080:1920,gblur=sigma=32[blur];[blur][fg]overlay=0:270"
    if snapshot.get("prepared_frame"):
        color = design["bottom"]["fill"][1:]
        layers += (
            ",eq=contrast=1.018:brightness=-0.008:saturation=0.98:gamma=1.012,"
            "colorbalance=rm=0.013:bm=-0.012:rh=0.006:bh=-0.006,unsharp=5:5:0.17:5:5:0.0,"
            + ("pad=360:640:0:90" if snapshot.get("preview") else "pad=1080:1920:0:270")
            + f":color=0x{color}"
        )
    elif layout(design) == "framed":
        # A flattened source is already portrait. Fit its picture to the new series frame.
        layers += (
            ",scale=1080:1360:force_original_aspect_ratio=increase,crop=1080:1360,pad=1080:1920:0:270:color=0x"
            + design["bottom"]["fill"][1:]
        )
    channels = ("rr", "rg", "rb", "gr", "gg", "gb", "br", "bg", "bb")
    settings = ":".join(f"{key}={value}" for key, value in zip(channels, matrix(design)))
    if design["filter"] != "natural" and design["strength"]:
        layers += ",format=gbrp,colorchannelmixer=" + settings
    layers += "[graded];[graded][1:v]overlay=0:0:format=auto,format=yuv420p[out]"
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-i",
        str(media),
        "-i",
        str(overlay),
        "-filter_complex_threads",
        "3",
        "-filter_complex",
        layers,
        "-map",
        "[out]",
        "-map",
        "0:a:0",
    ]
    audio = ["-c:a", "copy", "-movflags", "+faststart", str(target)]
    if os.access("/dev/dri/renderD128", os.R_OK | os.W_OK):
        gpu = args[:1] + ["-vaapi_device", "/dev/dri/renderD128"] + args[1:]
        index = gpu.index("-filter_complex") + 1
        gpu[index] = layers.replace("format=yuv420p[out]", "format=nv12,hwupload[out]")
        if subprocess.run(gpu + ["-c:v", "h264_vaapi", "-qp", "21"] + audio, check=False).returncode == 0:
            return
    run(*args, "-c:v", "libx264", "-preset", "fast", "-threads", "5", *audio)


def render_template(work, media, clip, target, duration, size, preview=False, report=None):
    design = clip["template"]["design"]
    framed = layout(design) == "framed"
    with tempfile.TemporaryDirectory(dir=work) as folder:
        temp = Path(folder)
        clean = temp / "picture.mp4"
        resize = ((360, 454) if framed else size) if preview else None
        with av.open(media) as src:
            v = src.streams.video[0]
            width, height = output_size(clip.get("video_format"), v.width, v.height)
        render_picture(media, clip, clean, 1360 if framed else height, work / "picture-cache", width, resize, report)
        if report:
            report("Applying style and audio")
        has_art = framed or any(design[k]["text"] or design[k]["opacity"] for k in ("top", "bottom"))
        if has_art or (design["filter"] != "natural" and design["strength"]):
            styled = temp / "styled.mp4"
            render_styled(clean, clip, dict(design=design, layout="full", prepared_frame=framed, preview=preview), styled)
            clean = styled
        return mix(clean, target, clip["sound"], clip["number"], duration, framed, clip.get("effects", {}))


def visible_cover(video, duration, effects, explicit):
    preferred = cover_time(duration, effects, explicit)
    if explicit or not effects.get("autoCover"):
        return preferred
    cap = cv2.VideoCapture(str(video))
    best, score = preferred, -1
    try:
        for at in dict.fromkeys((preferred, duration * .1, duration * .35, duration * .6, duration * .85)):
            cap.set(cv2.CAP_PROP_POS_MSEC, at * 1000)
            ok, frame = cap.read()
            if not ok:
                continue
            h, w = frame.shape[:2]
            center = frame[h//4:3*h//4, w//5:4*w//5]
            gray = cv2.cvtColor(cv2.resize(center, (48, 64)), cv2.COLOR_BGR2GRAY)
            contrast = float(np.percentile(gray, 90) - np.percentile(gray, 10))
            level = float(np.mean(gray))
            if 26 <= level <= 225 and contrast >= 24:
                return at
            value = min(level, 255-level) + contrast
            if value > score:
                best, score = at, value
    finally:
        cap.release()
    return best


def finish_edges(video, cover, content_frames, effects):
    """Dissolve the actual cover over frame zero; reserve the closing fade after the last word."""
    tail = tail_frames(effects)
    duration = (content_frames + tail) / 30
    opening, closing = edge_times(duration, effects)
    if not opening and not closing:
        return
    inputs = ["-i", video]
    graph = "[0:v:0]fps=30,setsar=1"
    if tail:
        graph += f",tpad=stop_mode=clone:stop={tail}"
    if opening:
        inputs += ["-loop", "1", "-framerate", "30", "-t", str(opening+1/30), "-i", cover]
        graph += (f"[base];[1:v:0]setsar=1,format=yuva420p,fade=t=out:st=0:d={opening:.8f}:alpha=1[cover];"
                  "[base][cover]overlay=eof_action=pass:repeatlast=0")
    if closing:
        start_frame = content_frames if tail else max(0, content_frames - round(closing*30) - 1)
        graph += f",fade=t=out:s={start_frame}:n={max(1,(tail-1) if tail else round(closing*30))}"
    graph += f",trim=end_frame={content_frames+tail},format=yuv420p[pic];[0:a:0]aresample=48000,apad,atrim=end_sample={(content_frames+tail)*1600}"
    if opening:
        graph += f",afade=t=in:d={min(.005,opening) if effects.get('speechTail') else opening:.8f}"
    if closing:
        start = content_frames/30 if tail else max(0,duration-closing-1/30)
        graph += f",afade=t=out:st={start:.8f}:d={closing:.8f}"
    faded = video.with_suffix(".fade.mp4")
    run("ffmpeg","-nostdin","-y","-v","error",*inputs,"-filter_complex_threads","3",
        "-filter_complex",graph+"[sound]","-map","[pic]","-map","[sound]",
        "-c:v","libx264","-preset","veryfast","-threads","4","-c:a","aac","-movflags","+faststart",faded)
    faded.replace(video)


def render(work, options):
    media = Path(options["source"]) if options.get("style") else work / "sources/video.mp4"
    out = work / "reels"
    out.mkdir(exist_ok=True)
    gains = {}
    with av.open(media) as src:
        source = src.streams.video[0]
        w, h = source.width, source.height
    for clip in options["clips"]:
        key = clip["id"]
        final = out / (key + ".final.mp4")
        if final.exists():
            continue  # Input to an approved export is immutable.
        progress(work, "Rendering " + clip["title"])
        fmt = clip.get("video_format")
        preview = bool(fmt and options.get("preview_id"))
        size = output_size(fmt, w, h, preview)
        report = partial(progress, work) if fmt else None
        if preview:
            report = partial(save, work.parent / f"preview-{options['preview_id']}.progress.json")
        video = out / (key + ".mp4")
        effects = clip.get("effects",{})
        frames, overlaps = timeline(clip["ranges"],effects)
        duration = (sum(frames)-sum(overlaps))/30
        content_frames = sum(frames)-sum(overlaps)
        if options.get("style"):
            style = options["style"]
            sound = style.get("sound")
            if sound:
                picture = video.with_suffix(".styled.mp4")
                render_styled(media, clip, style, picture)
                mix(picture, video, sound, clip["number"], duration, False)
                picture.unlink(missing_ok=True)
            else:
                render_styled(media, clip, style, video)
        elif clip.get("template"):
            gains[key] = render_template(work, media, clip, video, duration, size, preview, report)
        elif options["preset"] == "plain":
            render_picture(media, clip, video, 1920, work / "picture-cache")
        else:
            meta = json.loads((work / "meta.json").read_text())
            w, h = meta["width"], meta["height"]
            ch = int(min(h, w * 1360 / 1080) * 0.96) // 2 * 2
            cw = int(ch * 1080 / 1360) // 2 * 2
            x = int((w - cw) * clip["center"] / 100) // 2 * 2
            clean = re.sub(r"[{}\\\r\n]", " ", clip["title"])
            # Feed the branded compositor a continuous edited sequence. Its flash/zoom
            # transitions describe creative effects, and do not belong at editorial joins.
            with tempfile.TemporaryDirectory(dir=work) as tmp:
                stage = Path(tmp)
                (stage / "sources").mkdir()
                (stage / "reels").mkdir()
                encode(
                    media,
                    clip["ranges"],
                    clip["exposure"],
                    stage / "sources/video.mp4",
                    f"crop={cw}:{ch}:{x}:0,scale=1080:1360",
                )
                save(
                    stage / "reel-plans.json",
                    [
                        dict(
                            id=key,
                            cuts=[[0, duration]],
                            crop="1080:1360:0:0",
                            music=clip["music"],
                            display=clean,
                            title=clean,
                        )
                    ],
                )
                subprocess.run(
                    [sys.executable, ROOT / "render.py"],
                    env={**os.environ, "REEL_JOB": str(stage), "REEL_SERIES": options["series"]},
                    check=True,
                    timeout=14400,
                )
                (stage / "reels" / (key + ".mp4")).replace(video)
        cover_at = visible_cover(video,duration,effects,clip["cover"])
        cover = out / (key + ".jpg")
        cover.unlink(missing_ok=True)
        run(
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-ss",
            str(cover_at),
            "-i",
            video,
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-q:v",
            "3",
            cover,
        )
        if not cover.exists():
            raise ValueError("The cover is beyond the last video frame. Choose an earlier cover.")
        if report:
            report("Finishing fades and verifying the video")
        finish_edges(video, cover, content_frames, effects)
        duration += tail_frames(effects) / 30
        temp = out / (key + ".part.mp4")
        run(
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-i",
            video,
            "-i",
            cover,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-map",
            "1:v:0",
            "-c",
            "copy",
            "-disposition:v:1",
            "attached_pic",
            "-movflags",
            "+faststart",
            temp,
        )
        with av.open(temp) as src:
            v = src.streams.video[0]
            if (
                (v.width, v.height) != size
                or not src.streams.audio
                or abs(src.duration / 1e6 - duration) > 0.12
                or (fmt and any(
                    stream.duration is None or abs(float(stream.duration * stream.time_base) - duration) > 0.12
                    for stream in (v, src.streams.audio[0])
                ))
            ):
                raise ValueError("The rendered reel failed media verification.")
        temp.replace(final)
        video.unlink()
    return gains


def index_recording(work,options):
    from passage import speech_phrases
    from pipeline import NoSpeech
    media = Path(options["media"]) if "media" in options else work/"input.mp4"
    language = options.get("audio_language") or options["language"]
    if options.get("youtube"):
        try:
            prepare(work,options)
        except ValueError as error:
            if "recording has changed" not in str(error): raise
            save(work/"indexed.json",{"changed":True})
            return
        media = work/"sources/video.mp4"
        language = json.loads((work / "meta.json").read_text()).get("audio_language") or language
    elif "source" in options: browser_copy(Path(options["source"]), media)
    with av.open(media) as container:
        duration = container.duration/1e6
    cached = (work/"transcript.json").exists()
    if (not cached and options.get("replay_id") and language in ("auto", "hi")
            and not any(work.glob("*.json3"))):
        language = check_replay_captions(work, options["replay_id"], duration, language) or language
    verified = None
    if not cached and language == "hi" and options.get("selection_digest"):
        partial = json.loads((work / "selection-speech.json").read_text())
        if partial.get("digest") == options["selection_digest"] and partial.get("language") == "hi":
            verified = partial.get("segments")
    try:
        # A bounded Hindi repair runs only on the CPU. Leave the shared media
        # slot available for rendering and other foreground tasks.
        with (nullcontext() if cached or verified else engine_slot()):
            segments = transcript(work,media,language,duration=duration,verified=verified)
    except UnclearSpeech as error:
        save(work/"indexed.json", {"quality_error": str(error)})
        return
    except (NoSpeech,ValueError) as error:
        if "no speech" not in str(error).lower(): raise
        segments = []
    digest = ""
    if options.get("lookup"):
        with media.open("rb") as stream: digest = hashlib.file_digest(stream,"sha256").hexdigest()
    captions = next(work.glob("*.json3"),None)
    method = work / "speech-method.json"
    provenance = "youtube-captions" if captions else "cached-segments" if cached else "whisper"
    if not captions and method.exists():
        provenance = json.loads(method.read_text())["provenance"]
    save(work/"indexed.json",dict(duration=duration,media_digest=digest,segments=segments,
        phrases=speech_phrases(work,segments,duration),captions=json.loads(captions.read_text()) if captions else None,
        provenance=provenance))


if __name__ == "__main__":
    work = Path(sys.argv[2])
    options = json.loads((work / "options.json").read_text())
    action = sys.argv[1]
    long_video = (
        (action in ("export", "preview") and any(c.get("video_format") for c in options["clips"]))
        or (action == "picture" and options.get("video_format"))
    )
    if long_video:
        # A single manual worker processes these independently of model/automation work.
        os.nice(8)
    with (nullcontext() if long_video or action == "index" or (action == "topic" and "indexed_phrases" in options) else engine_slot()):
        if action == "index":
            index_recording(work,options)
        elif action == "prepare":
            prepare(work, options)
        elif action == "preview":
            from shutil import copyfile
            with tempfile.TemporaryDirectory(dir=work) as tmp:
                stage = Path(tmp)
                (stage/"sources").symlink_to(work/"sources",target_is_directory=True)
                copyfile(work/"meta.json",stage/"meta.json")
                (work/"picture-cache").mkdir(exist_ok=True)
                (stage/"picture-cache").symlink_to(work/"picture-cache", target_is_directory=True)
                gains = render(stage,options)
                save(work / f"preview-{options['preview_id']}.json", {"voiceGain": next(iter(gains.values()), 0)})
                next((stage/"reels").glob("*.final.mp4")).replace(work/f"preview-{options['preview_id']}.mp4")
        elif action == "export":
            render(work, options)
        elif action == "picture":
            from picture import analyze
            media = work / "sources/video.mp4"
            width, height = 1080, options.get("height", 1920)
            ranges = options["ranges"]
            if long_video:
                ranges = render_sections(ranges)
                if options["video_format"] != "vertical":
                    with av.open(media) as src:
                        v = src.streams.video[0]
                        width, height = output_size(options["video_format"], v.width, v.height)
            shots = analyze(media, ranges, work/"picture-cache", height, options.get("zoom", 100), width)
            save(work/"analysis-result.json", {"shots":shots})
        elif action == "overview":
            overview(work, work / "sources/video.mp4", options["duration"])
        elif action in ("initial", "more", "topic"):
            result = initial(work, options) if action in ("initial", "more") else topic_suggestion(work, options)
            save(work / "analysis-result.json", result)
        else:
            raise ValueError("Unknown media action.")
