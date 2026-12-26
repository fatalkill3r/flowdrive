"""Mix a continuous music bed under the finished speech edit."""

import math
import subprocess
from pathlib import Path

import numpy as np

from design import INSTRUMENTS
from pipeline import run
from effects import tail_frames


def signal_level(path, seconds, speech, *, quiet_audio=False):
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-t",
        str(seconds),
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "f32le",
        "-",
    ]
    if speech:
        # Keep just one RMS value per 100 ms, including speech late in long edits.
        levels = []
        with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
            for raw in iter(lambda: proc.stdout.read(800 * 4 * 100), b""):
                samples = np.frombuffer(raw, dtype="<f4")
                blocks = samples[: len(samples) // 800 * 800].reshape(-1, 800)
                levels.append(np.sqrt(np.mean(blocks**2, axis=1)))
            if proc.wait():
                raise ValueError("Could not measure the recording’s audio level.")
        energy = np.concatenate(levels) if levels else np.empty(0)
        if quiet_audio:
            # Ignore digital silence and quiet gaps relative to this recording.
            threshold = max(0.0003, float(np.percentile(energy, 90)) * 0.12) if len(energy) else 0
            active = energy[energy > threshold]
            if not len(active):
                return None
        else:
            active = energy[energy > 0.012]
        amplitude = float(np.median(active)) if len(active) else 10 ** (-35 / 20)
    else:
        # The music source is a fixed-length library track, before looping.
        samples = np.frombuffer(subprocess.check_output(cmd, timeout=60), dtype="<f4")
        amplitude = float(np.sqrt(np.mean(samples**2))) if len(samples) else 0
    return 20 * math.log10(max(0.00001, amplitude))


def mix(video, target, sound, number, duration, framed, effects=None):
    track = sound["track"]
    if track == "rotate":
        track = INSTRUMENTS[(number - 1) % len(INSTRUMENTS)]
    effects = effects or {}
    with_bed = track != "off" and sound["level"] > 0
    voice = signal_level(video, duration, True) if with_bed else None
    voice_gain = min(9, -20 - voice) if with_bed and framed else 0
    boost = effects.get("voiceGain", 0)
    if effects.get("autoVoice"):
        level = signal_level(video, duration, True, quiet_audio=True)
        boost = round(max(0, min(12, -20 - level - voice_gain)), 1) if level is not None else 0
    if not with_bed:
        if boost:
            run("ffmpeg", "-nostdin", "-y", "-v", "error", "-i", video, "-map", "0:v:0",
                "-map", "0:a:0", "-af", f"volume={boost}dB,alimiter=limit=0.95:level=0:latency=1",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", target)
        else:
            video.replace(target)
        return boost
    bed = Path(__file__).resolve().parents[2] / "static/audio/reels" / (track + ".m4a")
    bed_gain = (
        voice + voice_gain - 23 + 20 * math.log10(sound["level"] / 25) - signal_level(bed, duration, False)
    )
    # Make a single bed across editorial joins. Preserve source audio when the bed is switched off.
    voice_graph = f"[0:a:0]aresample=48000,aformat=channel_layouts=stereo,volume={voice_gain:.4f}dB"
    if effects.get("speechTail"):
        duration += tail_frames(effects)/30
        voice_graph += f",apad,atrim=duration={duration:.8f}"
    elif framed:
        voice_graph += f",afade=t=in:d=0.025,afade=t=out:st={max(0, duration - 0.08):.5f}:d=0.08"
    graph = voice_graph + (",asplit[voice][control];" if sound["duck"] else "[voice];")
    fade = min(3, duration * 0.25)
    graph += f"[1:a:0]atrim=duration={duration},asetpts=PTS-STARTPTS,volume={bed_gain:.4f}dB,afade=t=out:st={duration - fade:.5f}:d={fade:.5f}[bed];"
    if effects.get("fadeIn"):
        graph = graph.replace("[bed];", f",afade=t=in:d={effects['fadeIn']/1000:.6f}[bed];")
    label = "bed"
    if sound["duck"]:
        graph += "[bed][control]sidechaincompress=threshold=0.05:ratio=2:attack=35:release=420[quiet];"
        label = "quiet"
    voice_label = "voice"
    if boost:
        graph += f"[voice]volume={boost}dB[boosted];"
        voice_label = "boosted"
    graph += f"[{voice_label}][{label}]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=0:latency=1[mix]"
    run(
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-i",
        video,
        "-stream_loop", "-1",
        "-i",
        bed,
        "-filter_complex",
        graph,
        "-map",
        "0:v:0",
        "-map",
        "[mix]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-t",
        duration,
        "-movflags",
        "+faststart",
        target,
    )
    return boost
