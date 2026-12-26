"""Measure lighting and speaker position on original footage, before artwork and fades."""

import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import tempfile

import cv2
import numpy as np

if __package__:
    from .effects import PICTURE_VERSION, geometry
else:
    from effects import PICTURE_VERSION, geometry

# OpenCV Zoo YuNet 2023mar, distributed under assets/YuNet-LICENSE.
MODEL = Path(__file__).with_name("assets") / "face_detection_yunet_2023mar.onnx"
STEP = 500


def source_size(media):
    probe = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(media),
        ],
        text=True,
    )
    return tuple(map(int, probe.strip().split("x")))


def samples(media, begin, end, detector, size):
    w, h = size
    scale = min(1, 576 / max(w, h))
    width, height = max(2, round(w * scale)), max(2, round(h * scale))
    detector.setInputSize((width, height))
    # The first frame is also sampled for sub-half-second cuts.
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-threads",
        "3",
        "-ss",
        str(begin / 1000),
        "-t",
        str((end - begin) / 1000),
        "-i",
        str(media),
        "-an",
        "-filter_threads",
        "2",
        "-vf",
        f"fps=2:start_time=0:round=up,scale={width}:{height}",
        "-fps_mode",
        "vfr",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "bgr24",
        "-threads",
        "1",
        "-",
    ]
    previous = previous_hist = None
    with subprocess.Popen(command, stdout=subprocess.PIPE) as proc:
        while raw := proc.stdout.read(width * height * 3):
            frame = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            thumb = cv2.resize(gray, (48, 32), interpolation=cv2.INTER_AREA)
            delta = cv2.absdiff(thumb, previous) if previous is not None else None
            hist = cv2.calcHist([thumb], [0], None, [24], [0, 256])
            cv2.normalize(hist, hist, alpha=1, norm_type=cv2.NORM_L1)
            cut = delta is None or (
                delta.mean() > 27
                and np.mean(delta > 24) > 0.39
                and cv2.compareHist(previous_hist, hist, cv2.HISTCMP_BHATTACHARYYA)
                > 0.25
            )
            previous_hist = hist
            previous = thumb
            faces = []
            detections = detector.detect(frame)[1]
            for row in detections if detections is not None else ():
                x, y, fw, fh = row[:4]
                x1, x2 = max(0, int(x + fw * 0.2)), min(width, int(x + fw * 0.8))
                y1, y2 = max(0, int(y + fh * 0.26)), min(height, int(y + fh * 0.80))
                if x2 <= x1 or y2 <= y1 or fh < height * 0.055:
                    continue
                face = gray[y1:y2, x1:x2]
                # Stabilize the mouth region against translation and uniform lighting
                # changes. A still portrait in a book can also be detected as a face.
                mouth = cv2.resize(
                    face[face.shape[0] // 2 :], (16, 8), interpolation=cv2.INTER_AREA
                ).astype("float32")
                mouth -= mouth.mean()
                faces.append(
                    (
                        (x + fw * 0.5) / width,
                        (y + fh * 0.5) / height,
                        fw * fh / (width * height),
                        float(np.percentile(face, 55)),
                        mouth,
                        float(fw / width),
                        float(fh / height),
                    )
                )
            yield cut, faces, np.percentile(thumb, [45, 88]).tolist()
        if proc.wait():
            raise ValueError(
                "Could not read the selected footage for picture adjustments."
            )


def measure_shot(rows, begin, end):
    # Associate detections across samples. A brief obstruction or a passing face
    # should not make the crop jump to another subject.
    tracks = []
    for i, (faces, _) in enumerate(rows):
        used = set()
        for x, y, area, light, mouth, width, height in sorted(
            faces, key=lambda f: -f[2]
        ):
            candidates = [
                (abs(x - t[-1][1]) + abs(y - t[-1][2]), k)
                for k, t in enumerate(tracks)
                if k not in used and i - t[-1][0] <= 16
            ]
            distance, k = min(candidates, default=(1, len(tracks)))
            if distance > 0.19:
                k = len(tracks)
                tracks.append([])
            tracks[k].append(
                (i, float(x), float(y), float(area), light, mouth, width, height)
            )
            used.add(k)

    def score(track):
        return len(track) * statistics.median(p[3] for p in track) ** 0.55

    def still_portrait(track):
        if len(track) < 6:
            return False
        changes = [np.abs(a[5] - b[5]).mean() for a, b in zip(track, track[1:])]
        return np.percentile(changes, 75) < 1.3

    tracks = [track for track in tracks if not still_portrait(track)]
    tracks.sort(key=score, reverse=True)
    subject = tracks[0] if tracks and len(tracks[0]) >= max(1, len(rows) * 0.32) else []
    if subject and len(tracks) > 1 and score(tracks[1]) > score(subject) * 0.72:
        subject = []  # Comparable subjects: preserve the group.
    ambient, bright = np.median([r[1] for r in rows], axis=0)
    level = statistics.median(p[4] for p in subject) if subject else ambient
    # Backlight makes a low face reading more informative than scene average.
    target = 111 if subject and bright - level > 64 else (90 if subject else 76)
    lift = round(min(1.75, max(0, (target - level - 5) / 36)) * 4) / 4
    faces = [
        [begin + i * STEP, round(x, 5), round(y, 5), round(w, 5), round(h, 5)]
        for i, x, y, _, _, _, w, h in subject
    ]
    return dict(start=begin, end=end, lift=lift, faces=faces)


def measure_passage(frames, begin, end):
    if not frames:
        return [dict(start=begin, end=end, lift=0, faces=[])]
    # A brief flash or an object passing the lens can look like two cuts.
    cuts = [i for i, (cut, _, _) in enumerate(frames) if i and cut]
    boundaries = {0, len(frames)}
    while cuts:
        i = cuts.pop(0)
        if cuts and cuts[0] - i == 1:
            cuts.pop(0)
        else:
            boundaries.add(i)
    # Hold through momentary occlusion, then reveal the complete page/scene.
    gap = None
    for i, (_, faces, _) in enumerate(frames + [(False, [None], [])]):
        if not faces and gap is None:
            gap = i
        elif faces and gap is not None:
            # Keep the composition when a briefly obscured speaker returns.
            if i - gap >= (6 if gap == 0 or i == len(frames) else 16):
                boundaries.update((gap, i))
            gap = None
    edges = sorted(boundaries)
    return [
        measure_shot(
            [(faces, levels) for _, faces, levels in frames[a:b]],
            begin + a * STEP,
            end if b == len(frames) else begin + b * STEP,
        )
        for a, b in zip(edges, edges[1:])
    ]


# Reserve room at both sides and above the head. All geometry is in source fractions.
MARGIN = np.array([0.10, 0.06])
EYE_LINE = np.array([0.50, 0.36])


def envelope(boxes):
    low = np.percentile(boxes[:, :2], 3, axis=0)
    high = np.percentile(boxes[:, 2:], 97, axis=0)
    return low, high


def camera_origin(low, high, viewport):
    ideal = (low + high) / 2 - viewport * EYE_LINE
    # Keep asymmetric headroom if it still contains the complete movement envelope.
    lower = high - viewport * (1 - MARGIN)
    upper = low - viewport * MARGIN
    origin = np.where(
        lower <= upper, np.clip(ideal, lower, upper), (low + high - viewport) / 2
    )
    return np.clip(origin, 0, 1 - viewport)


def steady_points(times, boxes, viewport, envelope_bounds, start, end):
    low, high = envelope_bounds
    if np.any(high - low > viewport * (1 - 2 * MARGIN) + .001):
        # Long walks cannot always fit one portrait crop. Start at the first settled position.
        low, high = envelope(boxes[times < times[0] + 3000])
    origin = camera_origin(low, high, viewport)

    def point(t, at):
        return [int(t), *np.round(at + viewport * EYE_LINE, 6).tolist()]

    points = [point(start, origin)]
    since = last = None
    hold_until = start
    for i, (t, box) in enumerate(zip(times, boxes)):
        if t < hold_until:
            continue
        # At a source edge there is no further footage to pan into.
        left = np.where(origin > 0.001, origin + 0.05 * viewport, 0)
        right = np.where(origin + viewport < 0.999, origin + 0.95 * viewport, 1)
        side = np.where(box[:2] < left, -1, np.where(box[2:] > right, 1, 0))
        direction = tuple(side)
        if not np.any(side):
            since = None
        elif since is None or t - last > STEP * 1.5 or direction != prior_direction:
            since = t
        elif t - since >= 3000 and t + 2000 < end:
            # Look beyond the excursion to avoid panning after someone already returning.
            window = boxes[i:][times[i:] < t + 5000]
            destination = camera_origin(*envelope(window), viewport)
            if np.any((destination - origin) * side > 0.08 * viewport):
                points.extend([point(t, origin), point(t + 2000, destination)])
                origin = destination
                hold_until = t + 7000
            since = None
        prior_direction, last = direction, t
    return points


def frame_passage(shots, size, height, zoom, width=1080):
    w, h = size
    scale = max(width / w, height / h) / (0.96 if (width, height) == (1080, 1360) else 1) * zoom / 100
    uncropped = np.array([width / (w * scale), height / (h * scale)])
    measurements = []
    factor = 1.0
    for shot in shots:
        if not shot["faces"]:
            measurements.append(None)
            continue
        faces = np.asarray(shot["faces"])
        centers, half_sizes = faces[:, 1:3], faces[:, 3:5] / 2
        boxes = np.hstack(
            (np.maximum(0, centers - half_sizes), np.minimum(1, centers + half_sizes))
        )
        bounds = envelope(boxes)
        if zoom == 100:
            needed = np.maximum(0.001, bounds[1] - bounds[0]) / (1 - 2 * MARGIN)
            factor = min(factor, max(0.88, float(np.min(uncropped / needed))))
        measurements.append((faces[:, 0], boxes, bounds))
    # A single scale per passage avoids zooming between positions. Explicit zoom takes precedence.
    factor = round(factor, 5)
    viewport = np.minimum(1, uncropped / factor)
    result = []
    for shot, measurement in zip(shots, measurements):
        start, end = shot["start"], shot["end"]
        points = []
        if measurement is not None:
            times, boxes, bounds = measurement
            points = steady_points(times, boxes, viewport, bounds, start, end)
        result.append(
            dict(start=start, end=end, lift=shot["lift"], points=points, scale=factor)
        )
    return result


def analyze(media, ranges, cache, height=1920, zoom=100, width=1080, report=None):
    cv2.setNumThreads(2)
    detector = None
    cache.mkdir(exist_ok=True)
    stat = media.stat()
    size = source_size(media)
    result = []
    for index, (begin, end) in enumerate(ranges, 1):
        if report:
            report(f"Checking picture · section {index} of {len(ranges)}")
        identity = f"{PICTURE_VERSION}:{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{begin}:{end}"
        path = cache / (hashlib.sha256(identity.encode()).hexdigest() + ".json")
        if path.exists():
            result.extend(
                frame_passage(json.loads(path.read_text()), size, height, zoom, width)
            )
            continue
        if detector is None:
            detector = cv2.FaceDetectorYN.create(
                str(MODEL), "", (320, 320), 0.79, 0.3, 500
            )
        frames = list(samples(media, begin, end, detector, size))[
            : (end - begin + STEP - 1) // STEP
        ]
        shots = measure_passage(frames, begin, end)
        with tempfile.NamedTemporaryFile(mode="w", dir=cache, delete=False) as f:
            json.dump(shots, f)
        Path(f.name).replace(path)
        result.extend(frame_passage(shots, size, height, zoom, width))
    return result


def switches(entries):
    """Balanced time expression so long moving shots stay within ffmpeg parser limits."""
    if len(entries) == 1:
        return entries[0][1]
    mid = len(entries) // 2
    return f"if(lt(t,{entries[mid][0]:.3f}),{switches(entries[:mid])},{switches(entries[mid:])})"


def shot_filter(shots, begin, end, w, h, height, clip, width=1080):
    fx, center = clip["effects"], clip["center"]
    shots = [s for s in shots if begin <= s["start"] < end]

    def framing(effects, subject=None):
        return geometry(w, h, width, height, center, effects, subject)

    chain = framing(fx)
    if fx.get("autoSpeaker") and shots and not fx.get("fit"):
        tracked_fx = {**fx, "zoom": fx.get("zoom", 100) * shots[0]["scale"]}
        positions = [[], []]
        wide = []
        for shot in shots:
            pts = shot["points"]
            at = (shot["start"] - begin) / 1000
            wide.append((at, str(int(not pts))))
            for k, values in enumerate(positions, 1):
                values.append((at, str(pts[0][k]) if pts else ".5"))
                for left, right in zip(pts, pts[1:]):
                    t = (left[0] - begin) / 1000
                    delta = right[k] - left[k]
                    u = f"((t-{t:.3f})/{(right[0] - left[0]) / 1000:.3f})"
                    expr = (
                        f"{left[k]}+({delta:.6f})*{u}*{u}*(3-2*{u})"
                        if delta
                        else str(left[k])
                    )
                    values.append((t, expr))
                if len(pts) > 1:
                    values.append(((pts[-1][0] - begin) / 1000, str(pts[-1][k])))
        full = geometry(
            w, h, width, height, 50, {**fx, "fit": True, "zoom": 100, "vertical": 50}
        )
        if all(value == "1" for _, value in wide):
            chain = full
        else:
            chain = framing(tracked_fx, tuple(switches(values) for values in positions))
            if any(value == "1" for _, value in wide):
                chain = (
                    f"split[tracked][wide];[wide]{full}[context];[tracked]{chain}[person];"
                    f"[person][context]overlay=enable='{switches(wide)}'"
                )
    if fx.get("autoLight"):
        for lift in sorted({s["lift"] for s in shots if s["lift"]}):
            expr = f"val+{lift}*val*pow(1-val/maxval,3)"
            enabled = [
                ((s["start"] - begin) / 1000, str(int(s["lift"] == lift)))
                for s in shots
            ]
            chain += f",format=gbrp,lutrgb=r='{expr}':g='{expr}':b='{expr}'"
            if len(shots) > 1:
                chain += f":enable='{switches(enabled)}'"
    return chain
