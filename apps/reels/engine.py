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
from pathlib import Path

import av
import cv2
import numpy as np
from design import artwork, matrix, layout
from soundtrack import mix
from sequence import encode
from effects import geometry, timeline, edge_times, cover_time, tail_frames
from timeline_media import overview, topic_suggestion
from pipeline import ROOT, NoSpeech, engine_slot, hindi_reel_title, run, save, suggest, transcript, verified_candidates


def progress(work, message):
    save(work / "progress.json", message)


def download(work, options):
    from yt_dlp import YoutubeDL

    video_id = options["youtube"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Invalid YouTube recording.")
    url = "https://www.youtube.com/watch?v=" + video_id
    limit = options["max_bytes"]

    def check_source(info, *, incomplete=False):
        if info.get("live_status") in ("is_live", "is_upcoming"):
            return "Choose a completed YouTube recording."
        if (info.get("duration") or 0) > 4 * 3600:
            return "YouTube recordings must be under four hours."
        if (info.get("filesize") or 0) > limit:
            return "This recording exceeds the input size limit."

    lang = options["language"]
    opts = dict(
        quiet=True,
        noplaylist=True,
        cachedir=False,
        socket_timeout=30,
        retries=3,
        fragment_retries=3,
        max_filesize=limit,
        match_filter=check_source,
        format="bv[height<=1080][vcodec^=avc1]+ba[ext=m4a]/b[height<=1080]/bv[height<=1080]+ba/b",
        outtmpl=str(work / "download.%(ext)s"),
        merge_output_format="mp4",
        ffmpeg_location="/usr/bin",
        writethumbnail=False,
    )
    with YoutubeDL(opts) as dl:
        info = dl.extract_info(url, download=True)
    paths = [p for p in work.glob("download.*") if p.suffix in {".mp4", ".webm", ".mkv", ".mov", ".3gp"}]
    if not info or not paths:
        raise ValueError("YouTube could not supply this recording within the input limits.")
    if paths[0].stat().st_size > limit:
        paths[0].unlink()
        raise ValueError("This recording exceeds the input size limit.")
    # Caption availability varies independently from access to the recording.
    original = str(info.get("language") or "").split("-")[0]
    if options.get("hindi_channel") and info.get("channel_id") == options["hindi_channel"]:
        lang = "hi"
    save(work / "youtube-source.json", {"channel_id": info.get("channel_id"), "channel_name": info.get("channel")})
    preferred = original if lang == "auto" else lang
    if preferred:
        subs = {**(info.get("automatic_captions") or {}), **(info.get("subtitles") or {})}
        for key in (preferred + "-orig", preferred):
            candidates = [s for s in subs.get(key, []) if s.get("ext") == "json3"]
            if candidates:
                try:
                    with YoutubeDL(opts) as dl, dl.urlopen(candidates[0]["url"]) as response:
                        captions = json.loads(response.read(32 * 1024 * 1024))
                    if captions.get("events"):
                        save(work / "captions.json3", captions)
                except Exception:
                    pass  # Transcribe the audio when YouTube captions are unavailable.
                break
    return paths[0], info.get("title") or video_id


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
    progress(work, "Preparing the transcript")
    try:
        segments = transcript(work, media, options["language"])
    except (NoSpeech, ValueError) as exc:
        if options.get("monitored") and (isinstance(exc, NoSpeech) or str(exc) == "No speech detected."):
            return {"clips": []}
        raise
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
    if plans:
        auto_center(media, plans, 9 / 16 if options["preset"] == "plain" else 1080 / 1360)
    for p in plans:
        p["excerpt"] = " ".join(s[2] for s in segments if s[0] < p["end"] and s[1] > p["start"])[:3500]
        if options.get("monitored") and options["language"] == "hi":
            p["title"] = hindi_reel_title(p["title"], p["excerpt"])
    return {"clips": plans}


def render_picture(media, clip, target, height, cache):
    from picture import analyze, shot_filter
    with av.open(media) as src:
        w, h = src.streams.video[0].width, src.streams.video[0].height
    fx = clip.get("effects", {})
    if fx.get("autoLight") or fx.get("autoSpeaker"):
        shots = analyze(media, clip["ranges"], cache, height, fx.get("zoom",100))
        framing = partial(shot_filter, shots, w=w, h=h, height=height, clip=clip)
    else:
        framing = geometry(w, h, 1080, height, clip["center"], fx)
    encode(media, clip["ranges"], clip["exposure"], target, framing, fx)


def render_styled(media, clip, snapshot, target):
    design = snapshot["design"]
    overlay = target.with_suffix(".overlay.png")
    artwork(design, clip["title"]).save(overlay)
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
            f"pad=1080:1920:0:270:color=0x{color}"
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


def render_template(work, media, clip, target, duration):
    design = clip["template"]["design"]
    framed = layout(design) == "framed"
    with tempfile.TemporaryDirectory(dir=work) as folder:
        temp = Path(folder)
        clean = temp / "picture.mp4"
        render_picture(media, clip, clean, 1360 if framed else 1920, work / "picture-cache")
        has_art = framed or any(design[k]["text"] or design[k]["opacity"] for k in ("top", "bottom"))
        if has_art or (design["filter"] != "natural" and design["strength"]):
            styled = temp / "styled.mp4"
            render_styled(clean, clip, dict(design=design, layout="full", prepared_frame=framed), styled)
            clean = styled
        mix(clean, target, clip["sound"], clip["number"], duration, framed, clip.get("effects", {}))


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
    for clip in options["clips"]:
        key = clip["id"]
        final = out / (key + ".final.mp4")
        if final.exists():
            continue  # Input to an approved export is immutable.
        progress(work, "Rendering " + clip["title"])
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
            render_template(work, media, clip, video, duration)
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
                v.width != 1080
                or v.height != 1920
                or not src.streams.audio
                or abs(src.duration / 1e6 - duration) > 0.12
            ):
                raise ValueError("The rendered reel failed media verification.")
        temp.replace(final)
        video.unlink()


def index_recording(work,options):
    from passage import speech_phrases
    from pipeline import NoSpeech
    media = Path(options["media"]) if "media" in options else work/"input.mp4"
    if options.get("youtube"):
        try:
            prepare(work,options)
        except ValueError as error:
            if "recording has changed" not in str(error): raise
            save(work/"indexed.json",{"changed":True})
            return
        media = work/"sources/video.mp4"
    elif "source" in options: browser_copy(Path(options["source"]), media)
    with av.open(media) as container:
        duration = container.duration/1e6
    captions = next(work.glob("*.json3"),None)
    cached = (work/"transcript.json").exists()
    try:
        with (nullcontext() if cached else engine_slot()):
            segments = transcript(work,media,options["language"])
    except (NoSpeech,ValueError) as error:
        if "no speech" not in str(error).lower(): raise
        segments = []
    digest = ""
    if options.get("lookup"):
        with media.open("rb") as stream: digest = hashlib.file_digest(stream,"sha256").hexdigest()
    save(work/"indexed.json",dict(duration=duration,media_digest=digest,segments=segments,
        phrases=speech_phrases(work,segments,duration),captions=json.loads(captions.read_text()) if captions else None,
        provenance="youtube-captions" if captions else "cached-segments" if cached else "whisper"))


if __name__ == "__main__":
    work = Path(sys.argv[2])
    options = json.loads((work / "options.json").read_text())
    action = sys.argv[1]
    with (nullcontext() if action == "index" or (action == "topic" and "indexed_phrases" in options) else engine_slot()):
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
                render(stage,options)
                next((stage/"reels").glob("*.final.mp4")).replace(work/f"preview-{options['preview_id']}.mp4")
        elif action == "export":
            render(work, options)
        elif action == "picture":
            from picture import analyze
            shots = analyze(work/"sources/video.mp4", options["ranges"], work/"picture-cache",
                            options.get("height",1920), options.get("zoom",100))
            save(work/"analysis-result.json", {"shots":shots})
        elif action == "overview":
            overview(work, work / "sources/video.mp4", options["duration"])
        elif action in ("initial", "more", "topic"):
            result = initial(work, options) if action in ("initial", "more") else topic_suggestion(work, options)
            save(work / "analysis-result.json", result)
        else:
            raise ValueError("Unknown media action.")
