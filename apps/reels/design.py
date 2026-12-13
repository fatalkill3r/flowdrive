"""Template schema and transparent artwork shared by the live preview and video encoder."""

import re
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1080, 1920
MATRICES = {
    "natural": [1, 0, 0, 0, 1, 0, 0, 0, 1],
    "warm": [1.10, 0.035, 0, 0.02, 1, 0.005, 0, 0.01, 0.88],
    "cool": [0.90, 0.01, 0, 0, 1, 0.02, 0.01, 0.03, 1.08],
    "mono": [0.2126, 0.7152, 0.0722] * 3,
    "sepia": [0.393, 0.769, 0.189, 0.349, 0.686, 0.168, 0.272, 0.534, 0.131],
}
FILTER_NAMES = {
    "natural": "Original",
    "warm": "Warm light",
    "cool": "Cool light",
    "mono": "Black & white",
    "sepia": "Sepia",
}
FONTS = {"sans": "NotoSansDevanagari-Bold.ttf", "serif": "NotoSerifDevanagari-Bold.ttf"}


def band(text, ink, fill, opacity, height, align, size):
    return dict(text=text, ink=ink, fill=fill, opacity=opacity, height=height, align=align, size=size)


STARTERS = {
    "Midnight": dict(
        font="sans",
        filter="natural",
        strength=100,
        top=band("{title}", "#ffffff", "#152133", 82, 17, "left", 58),
        bottom=band("Reel Studio", "#ffdd94", "#152133", 72, 12, "left", 42),
    ),
    "Marigold": dict(
        font="serif",
        filter="warm",
        strength=65,
        top=band("{title}", "#402419", "#ffdc90", 92, 18, "center", 62),
        bottom=band("साप्ताहिक स्वाध्याय", "#fff1c9", "#612e30", 80, 13, "center", 46),
    ),
    "Silver screen": dict(
        font="serif",
        filter="mono",
        strength=100,
        top=band("{title}", "#ffffff", "#151515", 45, 18, "center", 58),
        bottom=band("From the collection", "#ffffff", "#151515", 60, 12, "right", 40),
    ),
}


SERIES = {"plain": "Plain vertical", "weekly": "साप्ताहिक स्वाध्याय", "siddha": "सिद्धचक्र महामण्डल विधान"}
TRACKS = {
    "off": "Original audio only",
    "rotate": "Rotate by reel",
    "keys": "Soft keys",
    "flute": "Airy flute",
    "bells": "Soft bells",
    "pad": "Ambient pad",
    "chimes": "Gentle chimes",
}
INSTRUMENTS = ("keys", "flute", "bells", "pad", "chimes")
SILENT_BED = dict(track="off", level=25, duck=True)


def valid_sound(value):
    if (
        not isinstance(value, dict)
        or value.get("track") not in tuple(TRACKS)
        or type(value.get("level")) is not int
        or not 0 <= value["level"] <= 100
        or type(value.get("duck")) is not bool
    ):
        raise ValueError("Choose a soundtrack and a level from 0 to 100.")
    return {key: value[key] for key in SILENT_BED}


def builtin(key):
    framed = key != "plain"
    fill = "#4f1624" if key == "siddha" else "#173c34"
    return dict(
        font="sans",
        filter="natural",
        strength=100,
        layout="framed" if framed else "full",
        sound={**SILENT_BED, "track": "rotate" if framed else "off"},
        top=band(
            SERIES[key] + "\n{title}" if framed else "",
            "#153c34",
            "#fcf5e8",
            100 if framed else 0,
            14,
            "center",
            63,
        ),
        bottom=band(
            "प्रकाश छाबड़ा जी\nश्री आदिनाथ दिगम्बर जैन मंदिर, इंदौर\nYouTube  ·  @jainlectures" if framed else "",
            "#fff8e9",
            fill,
            91 if framed else 0,
            21,
            "center",
            57,
        ),
    )


def builtin_entry(key):
    return {"key": key, "name": SERIES[key], "design": builtin(key)}


def layout(design):
    return design.get("layout", "full")


def validate_design(data):
    def number(value, lo, hi):
        if type(value) is not int or not lo <= value <= hi:
            raise ValueError(f"Enter a whole number between {lo} and {hi}.")
        return value

    def choice(value, options):
        if not isinstance(value, str) or value not in options:
            raise ValueError("Select one of the available design options.")
        return value

    def color(value):
        if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            raise ValueError("Choose a six-digit color.")
        return value.lower()

    if not isinstance(data, dict):
        raise ValueError("Choose a template design.")
    result = dict(
        font=choice(data.get("font"), FONTS),
        filter=choice(data.get("filter"), MATRICES),
        strength=number(data.get("strength"), 0, 100),
    )
    if "layout" in data:
        result["layout"] = choice(data["layout"], ("full", "framed"))
    if "sound" in data:
        result["sound"] = valid_sound(data["sound"])
    for side in ("top", "bottom"):
        part = data.get(side)
        if not isinstance(part, dict):
            raise ValueError("Both text bands need settings.")
        text = part.get("text")
        if (
            not isinstance(text, str)
            or len(text) > 180
            or len(text.splitlines()) > 4
            or any(ord(c) < 32 and c != "\n" for c in text)
        ):
            raise ValueError("Each band supports up to 180 characters across four lines.")
        result[side] = band(
            text,
            color(part.get("ink")),
            color(part.get("fill")),
            number(part.get("opacity"), 0, 100),
            number(part.get("height"), 6, 32),
            choice(part.get("align"), ("left", "center", "right")),
            number(part.get("size"), 28, 88),
        )
    return result


def matrix(design):
    amount = design["strength"] / 100
    return [
        round(base + (value - base) * amount, 6)
        for base, value in zip(MATRICES["natural"], MATRICES[design["filter"]])
    ]


@lru_cache(maxsize=160)
def font(family, size):
    return ImageFont.truetype(str(Path("/usr/share/fonts/truetype/noto") / FONTS[family]), size)


def lines_for(text, face, available):
    lines = []
    for paragraph in text.split("\n"):
        current = ""
        for word in paragraph.split():
            candidate = (current + " " + word).strip()
            if current and face.getlength(candidate) > available:
                lines.append(current)
                current = ""
            for char in word if face.getlength(word) > available else [word]:
                if current and face.getlength(current + char) > available:
                    lines.append(current)
                    current = ""
                current += (" " if current and char == word else "") + char
        lines.append(current)
    return lines


@lru_cache(maxsize=48)
def framed_labels(events):
    # libass matches the existing series typography, including Indic shaping.
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Label,Noto Sans Devanagari,55,&H00FFFFFF,&H00FFFFFF,&H0,&H0,0,0,0,0,100,100,0,0,1,0,0,8,50,50,0,1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "labels.ass"
        path.write_text(header + "\n".join(events), encoding="utf-8")
        raw = subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=black@0:s=1080x1920,format=rgba",
                "-filter_threads",
                "1",
                "-vf",
                f"ass={path}:alpha=1",
                "-frames:v",
                "1",
                "-threads",
                "1",
                "-pix_fmt",
                "rgba",
                "-f",
                "rawvideo",
                "-",
            ],
            timeout=15,
        )
    # Cache the compressed layer to bound memory across many template edits.
    from io import BytesIO

    packed = BytesIO()
    Image.frombytes("RGBA", (WIDTH, HEIGHT), raw).save(packed, "PNG")
    return packed.getvalue()


def framed_art(design, title):
    from io import BytesIO

    image = Image.new("RGBA", (WIDTH, HEIGHT))
    draw = ImageDraw.Draw(image)
    events = []
    for side in ("top", "bottom"):
        part = design[side]
        height = round((270 if side == "top" else 400) * part["height"] / (14 if side == "top" else 21))
        y = 0 if side == "top" else HEIGHT - height
        color = part["fill"] + f"{round(255 * part['opacity'] / 100):02x}"
        draw.rectangle((0, y, WIDTH, y + height - 1), fill=color)
        if part["opacity"]:
            if side == "top":
                draw.rectangle((72, height - 16, 1007, height - 14), fill="#c7a661" + color[-2:])
            else:
                draw.rectangle(
                    (420, y + round(height * 0.445), 659, y + round(height * 0.445) + 1),
                    fill="#d5b573" + color[-2:],
                )
        lines = part["text"].replace("{title}", title).splitlines()
        if not lines:
            continue
        offsets = [62 / 270, 123 / 270] if side == "top" else [28 / 400, 106 / 400, 198 / 400]
        if len(lines) > len(offsets):
            offsets = [(i + 0.3) / len(lines) for i in range(len(lines))]
        for i, line in enumerate(lines):
            main = i == 1 if side == "top" and len(lines) > 1 else i == 0
            scale = (43 / 63 if side == "top" else 37 / 57) if not main else 1
            size = round(part["size"] * scale)
            family = "Noto Serif Devanagari" if design["font"] == "serif" else "Noto Sans Devanagari"
            ink = part["ink"][1:]
            if side == "top" and not main and ink == "153c34":
                ink = "346554"
            if side == "bottom" and i == 2:
                family = "DejaVu Sans" if design["font"] == "sans" else family
                if ink == "fff8e9":
                    ink = "f4d995"
            bgr = ink[4:] + ink[2:4] + ink[:2]
            align, x = {"left": (7, 56), "center": (8, 540), "right": (9, 1024)}[part["align"]]
            # Fit long custom lines to the band before generating the ASS size.
            face = font(design["font"], size)
            size = max(10, min(size, round(size * 968 / max(1, face.getlength(line) * 0.76))))
            text = line.replace("\\", "＼").replace("{", "｛").replace("}", "｝")
            pos = y + round(height * (offsets[i] if len(lines) > 1 else 0.34))
            tags = rf"{{\an{align}\pos({x},{pos})\fn{family}\fs{size}\b{int(main)}\1c&H{bgr}&}}"
            events.append("Dialogue: 0,0:00:00.00,0:00:01.00,Label,,0,0,0,," + tags + text)
    if events:
        image.alpha_composite(Image.open(BytesIO(framed_labels(tuple(events)))).convert("RGBA"))
    return image


def artwork(design, title):
    if layout(design) == "framed":
        return framed_art(design, title)
    image = Image.new("RGBA", (WIDTH, HEIGHT))
    for side in ("top", "bottom"):
        p = design[side]
        height = round(HEIGHT * p["height"] / 100)
        y = 0 if side == "top" else HEIGHT - height
        alpha = round(p["opacity"] * 255 / 100)
        surface = Image.new("RGBA", (WIDTH, height), p["fill"] + f"{alpha:02x}")
        draw = ImageDraw.Draw(surface)
        text = p["text"].replace("{title}", title).strip()
        if not text:
            image.paste(surface, (0, y))
            continue
        for size in range(p["size"], 9, -2):
            face = font(design["font"], size)
            lines = lines_for(text, face, WIDTH - 112)
            label = "\n".join(lines)
            spacing = round(size * 0.16)
            box = draw.multiline_textbbox((0, 0), label, font=face, spacing=spacing, align=p["align"])
            if box[3] - box[1] <= height - 20:
                break
        width = box[2] - box[0]
        x = {"left": 56, "center": (WIDTH - width) / 2, "right": WIDTH - width - 56}[p["align"]] - box[0]
        draw.multiline_text(
            (x, (height - box[3] + box[1]) / 2 - box[1]),
            label,
            font=face,
            fill=p["ink"],
            spacing=spacing,
            align=p["align"],
        )
        image.paste(surface, (0, y))
    return image
