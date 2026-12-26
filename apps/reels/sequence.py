"""Assemble editorial cuts on a shared 30 fps / 48 kHz clock."""

import os
import subprocess
import tempfile
from pathlib import Path


from effects import timeline


def encode(source, ranges, exposure, target, picture_filter, effects=None, report=None):
    # Encoding one input interval at a time keeps decoder memory bounded on long source videos.
    # The lossless audio chunks are joined before the single AAC encode to avoid encoder delay at cuts.
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        work = Path(tmp)
        total_ms = frames_done = 0
        for i, (begin, end) in enumerate(ranges):
            if report:
                report(f"Encoding video · section {i+1} of {len(ranges)}")
            total_ms += end - begin
            stop_frame = (total_ms * 30 + 500) // 1000
            frames = stop_frame - frames_done
            frames_done = stop_frame
            # Decode a short lead-in so even a 40 ms cut in low-frame-rate footage has a picture.
            lead = min(1000, begin)
            lead_frames = (lead * 30 + 500) // 1000
            filters = [
                "fps=30:start_time=0",
                "tpad=stop_mode=clone:stop_duration=0.12",
                f"trim=start_frame={lead_frames}:end_frame={lead_frames + frames}",
                "setpts=PTS-STARTPTS",
                picture_filter(begin, end) if callable(picture_filter) else picture_filter,
                "setsar=1",
            ]
            if exposure:
                gain = 2 ** (exposure / 2.2)
                filters.append("format=gbrp,lutrgb=" + ":".join(f"{k}=val*{gain:.8f}" for k in "rgb"))
            filters.append("format=yuv420p")
            audio = (
                f"aresample=48000,apad,atrim=start_sample={lead * 48}:"
                f"end_sample={lead * 48 + frames * 1600},asetpts=PTS-STARTPTS"
            )
            path = work / f"{i}.mkv"
            cmd = [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-threads",
                "3",
                "-ss",
                str((begin - lead) / 1000),
                "-t",
                str((end - begin + lead + 120) / 1000),
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-filter_threads",
                "3",
                "-vf",
                ",".join(filters),
                "-af",
                audio,
                "-c:a",
                "pcm_s16le",
            ]
            if os.access("/dev/dri/renderD128", os.R_OK | os.W_OK):
                accelerated = cmd[:1] + ["-vaapi_device", "/dev/dri/renderD128"] + cmd[1:]
                idx = accelerated.index("-vf") + 1
                accelerated[idx] += ",format=nv12,hwupload"
                if (
                    subprocess.run(
                        accelerated + ["-c:v", "h264_vaapi", "-qp", "19", str(path)], timeout=1800
                    ).returncode
                    == 0
                ):
                    continue
            subprocess.run(
                cmd + ["-c:v", "libx264", "-threads", "4", "-preset", "veryfast", "-crf", "18", str(path)],
                check=True,
                timeout=1800,
            )
        if report:
            report("Joining picture and sound")
        counts, joins = timeline(ranges, effects or {})
        if any(joins):
            dissolve(work, target, counts, joins)
            return
        # The demuxer's default millisecond chunk durations would otherwise accumulate rounding at joins.
        cumulative = 0
        lines = []
        last = 0
        for i, (begin, end) in enumerate(ranges):
            cumulative += end - begin
            frame = (cumulative * 30 + 500) // 1000
            lines.extend([f"file '{i}.mkv'", f"duration {(frame - last) / 30:.9f}"])
            last = frame
        listing = work / "clips.txt"
        listing.write_text("\n".join(lines) + "\n")
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                str(listing),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-movflags",
                "+faststart",
                str(target),
            ],
            check=True,
            timeout=1800,
        )


def dissolve(work, target, counts, joins):
    """Blend adjacent frame windows with memory bounded by the longest join."""
    import av
    import numpy as np

    with av.open(work / "0.mkv") as first:
        stream = first.streams.video[0]
        size = f"{stream.width}x{stream.height}"
    audio_path = work / "speech.pcm"
    with audio_path.open("wb") as audio:
        for i, count in enumerate(counts):
            incoming = joins[i - 1] if i else 0
            outgoing = joins[i] if i < len(joins) else 0
            samples = (2 * count - incoming - outgoing) * 800
            # Pitch-preserving timing keeps both spoken lines intelligible through the dissolve.
            filters = ["apad", f"atrim=end_sample={samples}"]
            if incoming or outgoing:
                filters.insert(0, f"atempo={count * 1600 / samples:.9f}")
            if incoming:
                filters.append("afade=t=in:d=0.004")
            if outgoing:
                filters.append(f"afade=t=out:st={max(0, samples / 48000 - 0.004):.8f}:d=0.004")
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(work / f"{i}.mkv"),
                    "-vn",
                    "-af",
                    ",".join(filters),
                    "-ac",
                    "2",
                    "-ar",
                    "48000",
                    "-f",
                    "s16le",
                    "-",
                ],
                stdout=audio,
                check=True,
            )
    command = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-s",
        size,
        "-r",
        "30",
        "-i",
        "pipe:0",
        "-f",
        "s16le",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-i",
        str(audio_path),
        "-c:v",
        "libx264",
        "-threads",
        "4",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        str(target),
    ]
    pending = []
    with subprocess.Popen(command, stdin=subprocess.PIPE) as output:
        try:
            for i, count in enumerate(counts):
                incoming = joins[i - 1] if i else 0
                outgoing = joins[i] if i < len(joins) else 0
                tail = []
                with av.open(work / f"{i}.mkv") as source:
                    seen = 0
                    for n, frame in enumerate(source.decode(video=0)):
                        pixels = frame.to_ndarray(format="yuv420p")
                        if n < incoming:
                            weight = (n + 0.5) / incoming
                            pixels = np.rint(pending[n] * (1 - weight) + pixels * weight).astype("uint8")
                        if n >= count - outgoing:
                            tail.append(pixels)
                        else:
                            output.stdin.write(pixels.tobytes())
                        seen += 1
                    if seen != count:
                        raise ValueError("The source could not supply all selected frames.")
                pending = tail
            output.stdin.close()
            if output.wait():
                raise ValueError("Could not encode the transitions.")
        finally:
            if output.poll() is None:
                output.kill()
