"""Deterministic code-generated visuals (Tahap 4).

This module renders the informative visuals that complement real footage: an
animated historical timeline, a schematic map, a mechanism diagram, a
scientific explainer, a statistics chart, a before/after comparison, an
infographic, a conceptual simulation and a process illustration.

Design rules that must hold for every component:

* A frame is a pure function of ``(spec, frame_index)``. Nothing is carried
  from one frame to the next, so rendering frame 421 alone produces exactly
  the same pixels as rendering it after frames 0..420.
* Random-looking detail uses a fixed seed and a per-frame generator, never
  module-global state.
* Every visual keeps the same duration, resolution, frame rate and safe-area
  coordinates, so it can be edited into the timeline like a footage clip.
* Each visual carries its own documentation (type, purpose, data source,
  rendering parameters, generator, timing, component version and an
  illustrative/reconstruction disclosure) through :func:`describe_visual`.

Pillow rasterises the frames; FFmpeg encodes them. No other dependency is
used, and the bundled DejaVu fonts keep typography identical across runners.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import shutil
import subprocess
from pathlib import Path

try:  # pragma: no cover - exercised through the availability flag
    from PIL import Image, ImageDraw, ImageFont

    PIL_AVAILABLE = True
except Exception:  # pragma: no cover - environment without Pillow
    Image = ImageDraw = ImageFont = None
    PIL_AVAILABLE = False

COMPONENT_VERSION = "1.0.0"
GENERATOR_MODULE = "code_visuals"

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
DEFAULT_SEED = 20261129
DEFAULT_DURATION = 6.0

# Canvas-safe area for a 1080x1920 Reels frame: the platform UI covers the
# bottom band, and the existing caption style already reserves MarginV=420.
# Captions sit at MarginV=320-330, so generated content stops above them.
SAFE_TOP = 260
SAFE_BOTTOM = 1330

VISUAL_TYPES = (
    "timeline",
    "map",
    "mechanism",
    "explainer",
    "stat_chart",
    "before_after",
    "infographic",
    "simulation",
    "process",
)

VISUAL_TYPE_LABELS = {
    "timeline": "Historical timeline",
    "map": "Schematic map",
    "mechanism": "Mechanism diagram",
    "explainer": "Scientific explainer",
    "stat_chart": "Statistics chart",
    "before_after": "Before / after comparison",
    "infographic": "Infographic",
    "simulation": "Conceptual simulation",
    "process": "Process illustration",
}

# A visual that is not a recording of the event must say so on screen.
DEFAULT_DISCLOSURE = "Illustrative visual - not archive footage"

FONT_DIR = Path(__file__).with_name("fonts")
FONT_REGULAR = FONT_DIR / "DejaVuSans.ttf"
FONT_BOLD = FONT_DIR / "DejaVuSans-Bold.ttf"

PALETTE = {
    "background_top": (20, 30, 45),
    "background_bottom": (9, 14, 23),
    "panel": (30, 43, 61),
    "panel_edge": (58, 78, 104),
    "text": (240, 245, 252),
    "muted": (152, 168, 188),
    "axis": (74, 92, 116),
}

TYPE_ACCENTS = {
    "timeline": (255, 176, 64),
    "map": (94, 208, 255),
    "mechanism": (255, 128, 128),
    "explainer": (148, 224, 148),
    "stat_chart": (255, 196, 84),
    "before_after": (176, 160, 255),
    "infographic": (120, 210, 255),
    "simulation": (255, 140, 200),
    "process": (140, 220, 210),
}

_FONT_CACHE = {}
_BACKGROUND_CACHE = {}
_MEASURE_IMAGE = None
_MEASURE_DRAW = None


class VisualRenderingUnavailable(RuntimeError):
    """Raised when the rasteriser or FFmpeg needed for a visual is missing."""


# ---------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------


def clip01(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if value < 0 else 1.0 if value > 1 else value


def lerp(start, end, amount):
    return start + (end - start) * clip01(amount)


def ease_out_cubic(amount):
    amount = clip01(amount)
    return 1 - (1 - amount) ** 3


def stagger_progress(progress, index, count, span=0.55):
    """Local progress of item ``index`` inside a staggered reveal."""
    count = max(1, int(count))
    start = (index / count) * (1 - span)
    return clip01((progress - start) / span)


def _seed_for(spec, *extra):
    base = str(spec.get("seed", DEFAULT_SEED))
    component = str(spec.get("visual_type") or "")
    tail = ":".join(str(part) for part in extra)
    return "{}:{}:{}".format(base, component, tail)


def _rng(spec, *extra):
    """Per-call generator; identical inputs always give identical draws."""
    return random.Random(_seed_for(spec, *extra))


def _mixin(spec, key, default=None):
    data = spec.get("data") or {}
    params = spec.get("params") or {}
    if key in params:
        return params[key]
    if key in data:
        return data[key]
    return default


def spec_hash(spec):
    payload = json.dumps(spec, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def total_frames(spec):
    duration = float(spec.get("duration") or DEFAULT_DURATION)
    fps = int(spec.get("fps") or DEFAULT_FPS)
    return max(1, int(round(duration * fps)))


def frame_progress(spec, frame_index):
    frames = total_frames(spec)
    try:
        index = int(frame_index)
    except (TypeError, ValueError):
        raise ValueError("frame_index must be an integer")
    if index < 0:
        index = 0
    if index >= frames:
        index = frames - 1
    if frames == 1:
        return 1.0
    return index / float(frames - 1)


# ---------------------------------------------------------------------------
# Fonts, text and canvas helpers
# ---------------------------------------------------------------------------


def scale_for(width):
    return float(width) / 1080.0


def _px(value, scale):
    return max(1, int(round(float(value) * scale)))


def _font(size, bold=False):
    if not PIL_AVAILABLE:
        raise VisualRenderingUnavailable(
            "Pillow is required to render code-generated visuals. "
            "Install it with 'pip install -r requirements.txt'."
        )
    path = FONT_BOLD if bold else FONT_REGULAR
    if not Path(path).is_file():
        path = FONT_REGULAR if Path(FONT_REGULAR).is_file() else FONT_BOLD
    key = (str(path), max(1, int(size)))
    font = _FONT_CACHE.get(key)
    if font is None:
        font = ImageFont.truetype(str(path), key[1])
        _FONT_CACHE[key] = font
    return font


def _measure_draw():
    global _MEASURE_IMAGE, _MEASURE_DRAW
    if _MEASURE_DRAW is None:
        _MEASURE_IMAGE = Image.new("RGB", (8, 8))
        _MEASURE_DRAW = ImageDraw.Draw(_MEASURE_IMAGE)
    return _MEASURE_DRAW


def text_width(text, font):
    try:
        return float(_measure_draw().textlength(str(text), font=font))
    except Exception:
        return float(len(str(text))) * float(getattr(font, "size", 16)) * 0.55


def wrap_text(text, font, max_width, max_lines=None):
    words = str(text or "").split()
    if not words:
        return []
    lines = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if not current or text_width(candidate, font) <= max_width:
            current = candidate
            continue
        lines.append(current)
        current = word
        if max_lines and len(lines) >= max_lines:
            current = ""
            break
    if current and (not max_lines or len(lines) < max_lines):
        lines.append(current)
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines]
    if max_lines and lines:
        last = lines[-1]
        while text_width(last + "...", font) > max_width and " " in last:
            last = last.rsplit(" ", 1)[0]
        if last != lines[-1]:
            lines[-1] = last.rstrip(",;:") + "..."
    return lines


def draw_text_block(
    draw,
    xy,
    text,
    font,
    fill,
    max_width,
    line_spacing=1.22,
    max_lines=None,
    anchor="la",
):
    lines = wrap_text(text, font, max_width, max_lines=max_lines)
    x, y = xy
    line_height = float(getattr(font, "size", 16)) * line_spacing
    for line in lines:
        draw.text((x, y), line, font=font, fill=fill, anchor=anchor)
        y += line_height
    return y


def _background(width, height):
    key = (int(width), int(height))
    cached = _BACKGROUND_CACHE.get(key)
    if cached is not None:
        return cached
    image = Image.new("RGB", (key[0], key[1]), PALETTE["background_bottom"])
    draw = ImageDraw.Draw(image)
    top = PALETTE["background_top"]
    bottom = PALETTE["background_bottom"]
    for y in range(key[1]):
        amount = y / float(max(1, key[1] - 1))
        color = tuple(int(round(lerp(top[i], bottom[i], amount))) for i in range(3))
        draw.line([(0, y), (key[0], y)], fill=color)
    _BACKGROUND_CACHE[key] = image
    return image


def draw_chip(draw, xy, lines, font, fill, scale, align="center", line_spacing=1.18, bg=(11, 17, 26)):
    """Draw wrapped text on a solid chip so it stays readable over a diagram."""
    lines = [line for line in (lines or []) if line]
    if not lines:
        return 0
    pad_x = _px(14, scale)
    pad_y = _px(8, scale)
    line_height = float(getattr(font, "size", 16)) * line_spacing
    width = max(text_width(line, font) for line in lines)
    height = line_height * len(lines)
    x, y = xy
    if align == "center":
        left = x - width / 2.0
    elif align == "right":
        left = x - width
    else:
        left = x
    draw.rounded_rectangle(
        [left - pad_x, y - pad_y, left + width + pad_x, y + height + pad_y],
        radius=_px(12, scale),
        fill=bg,
    )
    for offset, line in enumerate(lines):
        draw.text(
            (left, y + offset * line_height),
            line,
            font=font,
            fill=fill,
        )
    return height + pad_y * 2


def _panel(draw, box, scale, fill=None, outline=None, width=None):
    draw.rounded_rectangle(
        box,
        radius=_px(28, scale),
        fill=fill or PALETTE["panel"],
        outline=outline or PALETTE["panel_edge"],
        width=width or _px(2, scale),
    )


def _accent(spec):
    explicit = (spec.get("params") or {}).get("accent")
    if isinstance(explicit, (list, tuple)) and len(explicit) >= 3:
        return tuple(int(c) for c in explicit[:3])
    return TYPE_ACCENTS.get(str(spec.get("visual_type")), (255, 176, 64))


def _title(draw, spec, geo, default=""):
    scale = geo["scale"]
    title = str(_mixin(spec, "title", default) or default)
    kicker = VISUAL_TYPE_LABELS.get(str(spec.get("visual_type")), "Visual")
    draw.text(
        (geo["left"], _px(300, scale)),
        kicker.upper(),
        font=_font(_px(30, scale), bold=True),
        fill=_accent(spec),
        anchor="la",
    )
    if title:
        draw_text_block(
            draw,
            (geo["left"], _px(360, scale)),
            title,
            _font(_px(52, scale), bold=True),
            PALETTE["text"],
            geo["width"] - geo["left"] * 2,
            line_spacing=1.16,
            max_lines=3,
        )


def _footer(draw, spec, geo):
    scale = geo["scale"]
    disclosure = spec.get("disclosure")
    if spec.get("illustrative") and disclosure:
        box_top = geo["height"] - _px(560, scale)
        draw.rounded_rectangle(
            [geo["left"], box_top, geo["width"] - geo["left"], box_top + _px(96, scale)],
            radius=_px(18, scale),
            fill=(30, 22, 12),
            outline=(120, 88, 42),
            width=_px(2, scale),
        )
        draw_text_block(
            draw,
            (geo["left"] + _px(24, scale), box_top + _px(18, scale)),
            disclosure,
            _font(_px(30, scale), bold=True),
            (255, 208, 132),
            geo["width"] - geo["left"] * 2 - _px(48, scale),
            max_lines=2,
        )
    source = (spec.get("data_source") or {}).get("citation")
    if source:
        draw_text_block(
            draw,
            (geo["left"], geo["height"] - _px(680, scale)),
            "Source: " + str(source),
            _font(_px(24, scale)),
            PALETTE["muted"],
            geo["width"] - geo["left"] * 2,
            max_lines=2,
        )


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------


def _draw_timeline(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Timeline")
    milestones = list(_mixin(spec, "milestones", []) or [])
    if not milestones:
        milestones = [{"label": "Start", "date": ""}, {"label": "Now", "date": ""}]
    milestones = milestones[:6]
    left = geo["left"] + _px(50, scale)
    right = geo["width"] - geo["left"] - _px(50, scale)
    axis_y = _px(840, scale)
    draw.line([(left, axis_y), (right, axis_y)], fill=PALETTE["axis"], width=_px(4, scale))
    reveal_x = lerp(left, right, ease_out_cubic(progress))
    draw.line([(left, axis_y), (reveal_x, axis_y)], fill=_accent(spec), width=_px(8, scale))

    count = len(milestones)
    for index, milestone in enumerate(milestones):
        position = index / float(max(1, count - 1)) if count > 1 else 0.0
        x = lerp(left, right, position)
        reached = reveal_x + 0.5 >= x
        radius = _px(20 if reached else 14, scale)
        dot_fill = _accent(spec) if reached else (52, 66, 86)
        draw.ellipse(
            [x - radius, axis_y - radius, x + radius, axis_y + radius],
            fill=dot_fill,
            outline=(10, 14, 22),
            width=_px(3, scale),
        )
        if index == count - 1 and reached:
            halo = radius + _px(14, scale)
            draw.ellipse(
                [x - halo, axis_y - halo, x + halo, axis_y + halo],
                outline=_accent(spec),
                width=_px(3, scale),
            )
        label_y = axis_y - _px(90, scale) if index % 2 == 0 else axis_y + _px(60, scale)
        label_width = (right - left) / max(1, count) + _px(40, scale)
        box_x = min(max(x - label_width / 2.0, geo["left"]), geo["width"] - geo["left"] - label_width)
        date_text = str(milestone.get("date") or "")
        if date_text:
            draw.text(
                (box_x + label_width / 2.0, label_y - _px(34, scale)),
                date_text,
                font=_font(_px(30, scale), bold=True),
                fill=_accent(spec) if reached else PALETTE["muted"],
                anchor="ma",
            )
        draw_text_block(
            draw,
            (box_x + label_width / 2.0, label_y + _px(6, scale)),
            str(milestone.get("label") or ""),
            _font(_px(28, scale)),
            PALETTE["text"] if reached else PALETTE["muted"],
            label_width,
            line_spacing=1.15,
            max_lines=3,
            anchor="ma",
        )
        draw.line(
            [(x, axis_y - radius - _px(6, scale)), (x, label_y - _px(10, scale))],
            fill=(46, 60, 80),
            width=_px(2, scale),
        )


def _draw_map(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Location")
    panel = [
        geo["left"],
        _px(560, scale),
        geo["width"] - geo["left"],
        _px(1320, scale),
    ]
    _panel(draw, panel, scale)
    # Schematic graticule: this is a diagram, never a claim of real geography.
    for step in range(1, 6):
        x = lerp(panel[0], panel[2], step / 6.0)
        draw.line([(x, panel[1]), (x, panel[3])], fill=(32, 44, 60), width=_px(2, scale))
    for step in range(1, 8):
        y = lerp(panel[1], panel[3], step / 8.0)
        draw.line([(panel[0], y), (panel[2], y)], fill=(32, 44, 60), width=_px(2, scale))

    points = list(_mixin(spec, "points", []) or [])
    if not points:
        points = [{"label": "A", "x": 0.22, "y": 0.68}, {"label": "B", "x": 0.74, "y": 0.3}]
    coords = []
    for point in points[:8]:
        px = lerp(panel[0] + _px(60, scale), panel[2] - _px(60, scale), clip01(point.get("x", 0.5)))
        py = lerp(panel[1] + _px(60, scale), panel[3] - _px(60, scale), clip01(point.get("y", 0.5)))
        coords.append((px, py, point))

    route = _mixin(spec, "route", None)
    if route is None:
        route = list(range(len(coords)))
    route = [int(index) for index in route if isinstance(index, int) or str(index).isdigit()]
    path_points = [coords[index][:2] for index in route if 0 <= int(index) < len(coords)]

    if len(path_points) >= 2:
        segments = len(path_points) - 1
        travel = ease_out_cubic(progress) * segments
        for index in range(segments):
            if travel <= index:
                break
            x1, y1 = path_points[index]
            x2, y2 = path_points[index + 1]
            portion = min(1.0, travel - index)
            draw.line(
                [(x1, y1), (lerp(x1, x2, portion), lerp(y1, y2, portion))],
                fill=_accent(spec),
                width=_px(8, scale),
            )

    for index, (px, py, point) in enumerate(coords):
        local = stagger_progress(progress, index, max(1, len(coords)), span=0.5)
        if local <= 0:
            continue
        radius = _px(18, scale) * (0.6 + 0.4 * ease_out_cubic(local))
        draw.ellipse(
            [px - radius, py - radius, px + radius, py + radius],
            fill=_accent(spec),
            outline=(8, 12, 18),
            width=_px(3, scale),
        )
        label = str(point.get("label") or "")
        if label:
            label_font = _font(_px(26, scale), bold=True)
            label_width = _px(300, scale)
            lines = wrap_text(label, label_font, label_width, max_lines=2)
            chip_width = max(text_width(line, label_font) for line in lines) + _px(28, scale)
            chip_x = min(max(px, panel[0] + chip_width / 2.0 + _px(8, scale)),
                         panel[2] - chip_width / 2.0 - _px(8, scale))
            draw_chip(
                draw,
                (chip_x, py + radius + _px(16, scale)),
                lines,
                label_font,
                PALETTE["text"],
                scale,
                align="center",
            )
    note = str(_mixin(spec, "note", "") or "")
    if note:
        draw_text_block(
            draw,
            (geo["left"], panel[3] + _px(30, scale)),
            note,
            _font(_px(26, scale)),
            PALETTE["muted"],
            geo["width"] - geo["left"] * 2,
            max_lines=2,
        )


def _draw_mechanism(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "How it works")
    stages = list(_mixin(spec, "stages", []) or [])
    if not stages:
        stages = [{"label": "Input"}, {"label": "Process"}, {"label": "Output"}]
    stages = stages[:5]
    top = _px(600, scale)
    available = _px(760, scale)
    gap = _px(36, scale)
    box_height = max(_px(96, scale), int((available - gap * (len(stages) - 1)) / len(stages)))
    for index, stage in enumerate(stages):
        local = stagger_progress(progress, index, len(stages), span=0.6)
        if local <= 0:
            continue
        y = top + index * (box_height + gap)
        box = [
            geo["left"],
            y,
            geo["width"] - geo["left"],
            y + box_height,
        ]
        inset = int(_px(40, scale) * (1 - ease_out_cubic(local)))
        _panel(
            draw,
            [box[0] + inset, box[1], box[2] - inset, box[3]],
            scale,
            outline=_accent(spec) if local >= 1 else PALETTE["panel_edge"],
        )
        draw.ellipse(
            [box[0] + _px(28, scale), y + box_height / 2 - _px(26, scale),
             box[0] + _px(80, scale), y + box_height / 2 + _px(26, scale)],
            fill=_accent(spec),
        )
        draw.text(
            (box[0] + _px(54, scale), y + box_height / 2),
            str(index + 1),
            font=_font(_px(30, scale), bold=True),
            fill=(12, 16, 22),
            anchor="mm",
        )
        text_x = box[0] + _px(104, scale)
        text_width = box[2] - text_x - _px(28, scale)
        draw_text_block(
            draw,
            (text_x, y + _px(20, scale)),
            str(stage.get("label") or ""),
            _font(_px(36, scale), bold=True),
            PALETTE["text"],
            text_width,
            max_lines=2,
        )
        detail = str(stage.get("detail") or "")
        if detail:
            draw_text_block(
                draw,
                (text_x, y + box_height - _px(52, scale)),
                detail,
                _font(_px(26, scale)),
                PALETTE["muted"],
                text_width,
                max_lines=2,
            )
        if index < len(stages) - 1:
            arrow_x = geo["width"] / 2.0
            arrow_top = y + box_height + _px(4, scale)
            arrow_bottom = arrow_top + gap - _px(8, scale)
            draw.line([(arrow_x, arrow_top), (arrow_x, arrow_bottom)], fill=_accent(spec), width=_px(4, scale))
            draw.polygon(
                [
                    (arrow_x - _px(10, scale), arrow_bottom - _px(10, scale)),
                    (arrow_x + _px(10, scale), arrow_bottom - _px(10, scale)),
                    (arrow_x, arrow_bottom + _px(4, scale)),
                ],
                fill=_accent(spec),
            )


def _draw_explainer(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Explainer")
    center_x = geo["width"] / 2.0
    center_y = _px(800, scale)
    radius = _px(200, scale)
    pulse = 1.0 + 0.02 * math.sin(progress * math.tau)
    draw.ellipse(
        [center_x - radius * pulse, center_y - radius * pulse,
         center_x + radius * pulse, center_y + radius * pulse],
        outline=_accent(spec),
        width=_px(6, scale),
    )
    for ring in (0.68, 0.4):
        ring_radius = radius * ring
        draw.ellipse(
            [center_x - ring_radius, center_y - ring_radius,
             center_x + ring_radius, center_y + ring_radius],
            outline=(48, 66, 88),
            width=_px(3, scale),
        )
    subject = str(_mixin(spec, "subject", "") or "")
    if subject:
        draw_text_block(
            draw,
            (center_x, center_y),
            subject,
            _font(_px(30, scale), bold=True),
            PALETTE["text"],
            radius * 1.2,
            max_lines=3,
            anchor="mm",
        )

    callouts = [item for item in (_mixin(spec, "callouts", []) or []) if isinstance(item, dict)][:5]
    # Numbered markers sit on the diagram; the legend below carries the words so
    # no callout can be pushed off the safe area.
    for index in range(len(callouts)):
        angle = -math.pi / 2 + index * (math.tau / max(1, len(callouts)))
        marker_x = center_x + math.cos(angle) * radius
        marker_y = center_y + math.sin(angle) * radius
        marker_radius = _px(24, scale)
        draw.ellipse(
            [marker_x - marker_radius, marker_y - marker_radius,
             marker_x + marker_radius, marker_y + marker_radius],
            fill=_accent(spec),
            outline=(10, 14, 22),
            width=_px(3, scale),
        )
        draw.text(
            (marker_x, marker_y),
            str(index + 1),
            font=_font(_px(24, scale), bold=True),
            fill=(10, 14, 20),
            anchor="mm",
        )

    legend_top = _px(1080, scale)
    legend_bottom = _px(1340, scale)
    row_height = (legend_bottom - legend_top) / float(max(1, len(callouts)))
    for index, callout in enumerate(callouts):
        local = stagger_progress(progress, index, max(1, len(callouts)), span=0.6)
        if local <= 0:
            continue
        y = legend_top + index * row_height
        draw.ellipse(
            [geo["left"], y, geo["left"] + _px(46, scale), y + _px(46, scale)],
            fill=_accent(spec),
        )
        draw.text(
            (geo["left"] + _px(23, scale), y + _px(23, scale)),
            str(index + 1),
            font=_font(_px(26, scale), bold=True),
            fill=(10, 14, 20),
            anchor="mm",
        )
        text_x = geo["left"] + _px(66, scale)
        text_width = geo["width"] - geo["left"] - text_x
        label = str(callout.get("label") or "")
        used = draw_text_block(
            draw,
            (text_x, y - _px(4, scale)),
            label,
            _font(_px(28, scale), bold=True),
            PALETTE["text"] if local >= 1 else PALETTE["muted"],
            text_width,
            max_lines=2,
        )
        detail = str(callout.get("detail") or "")
        if detail and row_height >= _px(96, scale):
            draw_text_block(
                draw,
                (text_x, used + _px(2, scale)),
                detail,
                _font(_px(23, scale)),
                PALETTE["muted"],
                text_width,
                max_lines=1,
            )


def _draw_stat_chart(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Data")
    series = list(_mixin(spec, "series", []) or [])
    series = [item for item in series if isinstance(item, dict)][:6]
    if not series:
        series = [{"label": "A", "value": 1.0}, {"label": "B", "value": 0.6}]
    values = []
    for item in series:
        try:
            values.append(max(0.0, float(item.get("value", 0))))
        except (TypeError, ValueError):
            values.append(0.0)
    maximum = _mixin(spec, "max_value", None)
    try:
        maximum = float(maximum) if maximum not in (None, "") else max(values or [1.0])
    except (TypeError, ValueError):
        maximum = max(values or [1.0])
    maximum = maximum if maximum > 0 else 1.0
    # Round the axis up to a readable step instead of an arbitrary maximum.
    magnitude = 10 ** math.floor(math.log10(maximum))
    for step in (1, 2, 2.5, 5, 10):
        if maximum <= step * magnitude:
            maximum = step * magnitude
            break

    chart_left = geo["left"] + _px(30, scale)
    chart_right = geo["width"] - geo["left"] - _px(30, scale)
    baseline = _px(1240, scale)
    chart_top = _px(660, scale)
    unit = str(_mixin(spec, "unit", "") or "")
    draw.line([(chart_left, baseline), (chart_right, baseline)], fill=PALETTE["axis"], width=_px(4, scale))
    for step in range(1, 5):
        y = lerp(baseline, chart_top, step / 4.0)
        draw.line([(chart_left, y), (chart_right, y)], fill=(30, 42, 58), width=_px(2, scale))
        draw.text(
            (chart_left - _px(16, scale), y),
            "{:g}".format(maximum * step / 4.0),
            font=_font(_px(22, scale)),
            fill=PALETTE["muted"],
            anchor="rm",
        )
    slot = (chart_right - chart_left) / max(1, len(series))
    bar_width = min(_px(130, scale), slot * 0.55)
    for index, item in enumerate(series):
        local = ease_out_cubic(stagger_progress(progress, index, len(series), span=0.55))
        height = (values[index] / maximum) * (baseline - chart_top - _px(20, scale))
        x_center = chart_left + slot * (index + 0.5)
        top = baseline - height * local
        draw.rounded_rectangle(
            [x_center - bar_width / 2.0, top, x_center + bar_width / 2.0, baseline],
            radius=_px(12, scale),
            fill=_accent(spec),
        )
        if local > 0.05:
            label = "{:g}{}".format(values[index], (" " + unit) if unit else "")
            draw.text(
                (x_center, top - _px(18, scale)),
                label,
                font=_font(_px(28, scale), bold=True),
                fill=PALETTE["text"],
                anchor="mb",
            )
        draw_text_block(
            draw,
            (x_center, baseline + _px(18, scale)),
            str(item.get("label") or ""),
            _font(_px(24, scale)),
            PALETTE["muted"],
            slot - _px(10, scale),
            max_lines=2,
            anchor="ma",
        )


def _draw_before_after(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Comparison")
    before = _mixin(spec, "before", {}) or {}
    after = _mixin(spec, "after", {}) or {}
    panel_top = _px(600, scale)
    panel_bottom = _px(1240, scale)
    divider = lerp(panel_top, panel_bottom, ease_out_cubic(progress))
    left_box = [geo["left"], panel_top, geo["width"] - geo["left"], panel_bottom]
    _panel(draw, left_box, scale, fill=(18, 26, 38))
    # The "after" band grows from the top; labels stay anchored to their half.
    # At progress 0 the divider sits exactly on the panel top, so the band has
    # no height yet: clamping keeps y1 >= y0 instead of passing an inverted box
    # to PIL, which raised "y1 must be greater than or equal to y0".
    band_top = panel_top + _px(3, scale)
    band_bottom = max(band_top, min(divider, panel_bottom - _px(3, scale)))
    draw.rectangle(
        [left_box[0] + _px(3, scale), band_top, left_box[2] - _px(3, scale), band_bottom],
        fill=(24, 40, 58),
    )
    draw.line(
        [(left_box[0], divider), (left_box[2], divider)],
        fill=_accent(spec),
        width=_px(6, scale),
    )
    for data, half_top, half_bottom, caption in (
        (after, panel_top, min(divider, panel_bottom), "AFTER"),
        (before, max(divider, panel_top), panel_bottom, "BEFORE"),
    ):
        if half_bottom - half_top < _px(90, scale):
            continue
        draw.text(
            (left_box[0] + _px(36, scale), half_top + _px(28, scale)),
            caption,
            font=_font(_px(26, scale), bold=True),
            fill=_accent(spec),
        )
        draw_text_block(
            draw,
            (left_box[0] + _px(36, scale), half_top + _px(70, scale)),
            str(data.get("label") or ""),
            _font(_px(40, scale), bold=True),
            PALETTE["text"],
            left_box[2] - left_box[0] - _px(72, scale),
            max_lines=2,
        )
        detail = str(data.get("detail") or "")
        if detail:
            draw_text_block(
                draw,
                (left_box[0] + _px(36, scale), half_top + _px(70, scale) + _px(104, scale)),
                detail,
                _font(_px(26, scale)),
                PALETTE["muted"],
                left_box[2] - left_box[0] - _px(72, scale),
                max_lines=3,
            )


def _draw_infographic(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Key figures")
    cards = list(_mixin(spec, "cards", []) or [])
    cards = [card for card in cards if isinstance(card, dict)][:4]
    if not cards:
        cards = [{"value": "", "label": "Detail"}]
    columns = 2 if len(cards) > 1 else 1
    rows = int(math.ceil(len(cards) / float(columns)))
    grid_top = _px(640, scale)
    grid_bottom = _px(1260, scale)
    gap = _px(24, scale)
    cell_width = ((geo["width"] - geo["left"] * 2) - gap * (columns - 1)) / columns
    cell_height = ((grid_bottom - grid_top) - gap * (rows - 1)) / max(1, rows)
    for index, card in enumerate(cards):
        local = stagger_progress(progress, index, len(cards), span=0.6)
        if local <= 0:
            continue
        row = index // columns
        column = index % columns
        x = geo["left"] + column * (cell_width + gap)
        y = grid_top + row * (cell_height + gap)
        grow = ease_out_cubic(local)
        box = [x, y + (1 - grow) * cell_height * 0.15, x + cell_width, y + cell_height]
        _panel(draw, box, scale)
        value = str(card.get("value") or "")
        if value:
            draw_text_block(
                draw,
                (x + _px(26, scale), y + _px(40, scale)),
                value,
                _font(_px(64, scale), bold=True),
                _accent(spec),
                cell_width - _px(52, scale),
                max_lines=1,
            )
        draw_text_block(
            draw,
            (x + _px(26, scale), y + _px(150, scale)),
            str(card.get("label") or ""),
            _font(_px(28, scale)),
            PALETTE["text"],
            cell_width - _px(52, scale),
            max_lines=4,
        )


def _draw_simulation(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Simulation")
    center_x = geo["width"] / 2.0
    center_y = _px(920, scale)
    count = int(_mixin(spec, "count", 26) or 26)
    count = max(4, min(80, count))
    kind = str(_mixin(spec, "kind", "orbit") or "orbit")
    rng = _rng(spec, "simulation")
    seeds = [(rng.random(), rng.random(), rng.random()) for _ in range(count)]
    elapsed = progress * float(spec.get("duration") or DEFAULT_DURATION)
    for index, (a, b, c) in enumerate(seeds):
        if kind == "orbit":
            angle = (a * math.tau) + progress * math.tau * (0.6 + b)
            radius = _px(120, scale) + b * _px(240, scale)
            x = center_x + math.cos(angle) * radius
            y = center_y + math.sin(angle) * radius * 0.72
        else:
            x = lerp(geo["left"], geo["width"] - geo["left"], a)
            drift = math.sin(progress * math.tau * (0.5 + c) + index) * _px(60, scale)
            y = center_y + drift + (b - 0.5) * _px(420, scale)
        size = _px(6, scale) + _px(10, scale) * c
        color = _accent(spec) if index % 3 else (140, 200, 255)
        draw.ellipse([x - size, y - size, x + size, y + size], fill=color)
    note = str(_mixin(spec, "note", "") or "Conceptual model, not a measurement.")
    draw_text_block(
        draw,
        (geo["left"], _px(1280, scale)),
        note,
        _font(_px(26, scale)),
        PALETTE["muted"],
        geo["width"] - geo["left"] * 2,
        max_lines=3,
    )
    clock = "{:04.1f}s".format(elapsed)
    draw.text(
        (geo["width"] - geo["left"], _px(860, scale)),
        clock,
        font=_font(_px(26, scale), bold=True),
        fill=PALETTE["muted"],
        anchor="ra",
    )


def _draw_process(image, draw, spec, progress, geo):
    scale = geo["scale"]
    _title(draw, spec, geo, "Process")
    steps = list(_mixin(spec, "steps", []) or [])
    steps = [step for step in steps if isinstance(step, dict)][:5]
    if not steps:
        steps = [{"label": "Step"}]
    left = geo["left"] + _px(30, scale)
    top = _px(600, scale)
    bottom = _px(1260, scale)
    line_x = left + _px(30, scale)
    spacing = (bottom - top) / max(1, len(steps) - 1) if len(steps) > 1 else 0
    draw.line([(line_x, top), (line_x, bottom)], fill=(38, 52, 70), width=_px(6, scale))
    travel = ease_out_cubic(progress) * bottom
    draw.line([(line_x, top), (line_x, min(travel, bottom))], fill=_accent(spec), width=_px(6, scale))
    for index, step in enumerate(steps):
        y = top + spacing * index
        local = stagger_progress(progress, index, len(steps), span=0.55)
        radius = _px(28, scale)
        draw.ellipse(
            [line_x - radius, y - radius, line_x + radius, y + radius],
            fill=_accent(spec) if local > 0 else (44, 58, 78),
            outline=(8, 12, 18),
            width=_px(3, scale),
        )
        draw.text(
            (line_x, y),
            str(index + 1),
            font=_font(_px(28, scale), bold=True),
            fill=(10, 14, 20),
            anchor="mm",
        )
        text_x = line_x + _px(70, scale)
        width = geo["width"] - geo["left"] - text_x
        draw_text_block(
            draw,
            (text_x, y - _px(34, scale)),
            str(step.get("label") or ""),
            _font(_px(32, scale), bold=True),
            PALETTE["text"] if local > 0 else PALETTE["muted"],
            width,
            max_lines=2,
        )
        detail = str(step.get("detail") or "")
        if detail and local > 0:
            draw_text_block(
                draw,
                (text_x, y + _px(10, scale)),
                detail,
                _font(_px(25, scale)),
                PALETTE["muted"],
                width,
                max_lines=2,
            )


COMPONENTS = {
    "timeline": _draw_timeline,
    "map": _draw_map,
    "mechanism": _draw_mechanism,
    "explainer": _draw_explainer,
    "stat_chart": _draw_stat_chart,
    "before_after": _draw_before_after,
    "infographic": _draw_infographic,
    "simulation": _draw_simulation,
    "process": _draw_process,
}


# ---------------------------------------------------------------------------
# Spec handling, documentation and rendering
# ---------------------------------------------------------------------------


def normalize_spec(spec):
    """Return a complete, validated copy of a visual specification."""
    if not isinstance(spec, dict):
        raise ValueError("A code visual specification must be an object.")
    normalized = json.loads(json.dumps(spec, ensure_ascii=False, default=str))
    visual_type = str(normalized.get("visual_type") or "").strip()
    if visual_type not in COMPONENTS:
        raise ValueError(
            "Unknown code visual type {!r}. Known types: {}.".format(
                visual_type, ", ".join(VISUAL_TYPES)
            )
        )
    normalized["visual_type"] = visual_type
    normalized.setdefault("params", {})
    normalized.setdefault("data", {})
    if not isinstance(normalized["params"], dict) or not isinstance(normalized["data"], dict):
        raise ValueError("'params' and 'data' must be objects.")
    normalized["width"] = int(normalized.get("width") or normalized["params"].get("width") or DEFAULT_WIDTH)
    normalized["height"] = int(normalized.get("height") or normalized["params"].get("height") or DEFAULT_HEIGHT)
    normalized["fps"] = int(normalized.get("fps") or normalized["params"].get("fps") or DEFAULT_FPS)
    normalized["seed"] = int(normalized.get("seed") or normalized["params"].get("seed") or DEFAULT_SEED)
    normalized["duration"] = float(normalized.get("duration") or DEFAULT_DURATION)
    if normalized["duration"] <= 0:
        raise ValueError("A code visual needs a positive duration.")
    if normalized["fps"] <= 0:
        raise ValueError("A code visual needs a positive frame rate.")
    if normalized["width"] < 2 or normalized["height"] < 2:
        raise ValueError("A code visual needs a usable resolution.")
    normalized["component_version"] = str(normalized.get("component_version") or COMPONENT_VERSION)
    normalized["illustrative"] = bool(normalized.get("illustrative", True))
    normalized.setdefault("disclosure", DEFAULT_DISCLOSURE if normalized["illustrative"] else "")
    normalized.setdefault("purpose", "")
    normalized.setdefault("data_source", {})
    return normalized


def validate_spec(spec):
    errors = []
    try:
        normalize_spec(spec)
    except ValueError as exc:
        errors.append(str(exc))
    if isinstance(spec, dict):
        if not str(spec.get("purpose") or "").strip():
            errors.append("purpose is required")
        source = spec.get("data_source")
        if source is not None and not isinstance(source, dict):
            errors.append("data_source must be an object")
    return errors


NORMALIZED_SPEC_KEYS = (
    "visual_type", "params", "data", "width", "height", "fps", "seed",
    "duration", "component_version", "illustrative", "disclosure", "purpose",
    "data_source", "title",
)


def _spec_signature(spec):
    subset = {key: spec.get(key) for key in NORMALIZED_SPEC_KEYS if key in spec}
    return json.dumps(subset, sort_keys=True, ensure_ascii=False, default=str)


def render_frame(spec, frame_index, *, width=None, height=None, fps=None):
    """Render one frame. Pure: the same inputs always give the same pixels."""
    normalized = normalize_spec(spec)
    if width:
        normalized["width"] = int(width)
    if height:
        normalized["height"] = int(height)
    if fps:
        normalized["fps"] = int(fps)
    progress = frame_progress(normalized, frame_index)
    image = _background(normalized["width"], normalized["height"]).copy()
    draw = ImageDraw.Draw(image)
    scale = scale_for(normalized["width"])
    geo = {
        "width": normalized["width"],
        "height": normalized["height"],
        "scale": scale,
        "left": _px(70, scale),
    }
    COMPONENTS[normalized["visual_type"]](image, draw, normalized, progress, geo)
    _footer(draw, normalized, geo)
    return image


def render_frame_rgb(spec, frame_index, **kwargs):
    return render_frame(spec, frame_index, **kwargs).convert("RGB").tobytes()


def frame_digest(spec, frame_index, **kwargs):
    return hashlib.sha256(render_frame_rgb(spec, frame_index, **kwargs)).hexdigest()


def render_still(spec, at_seconds, path):
    normalized = normalize_spec(spec)
    fps = int(normalized["fps"])
    index = int(round(max(0.0, float(at_seconds)) * fps))
    image = render_frame(normalized, index)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(destination)
    return destination


def _ffmpeg_binary(ffmpeg=None):
    binary = ffmpeg or "ffmpeg"
    if shutil.which(binary) is None:
        raise VisualRenderingUnavailable(
            "FFmpeg is required to encode code-generated visuals."
        )
    return binary


def render_visual_video(
    spec,
    output_path,
    *,
    duration=None,
    fps=None,
    width=None,
    height=None,
    ffmpeg=None,
    preset="veryfast",
    crf="20",
    log=None,
):
    """Encode the visual into a footage-compatible MP4 segment."""
    normalized = normalize_spec(spec)
    if duration is not None:
        normalized["duration"] = float(duration)
    if fps:
        normalized["fps"] = int(fps)
    if width:
        normalized["width"] = int(width)
    if height:
        normalized["height"] = int(height)
    normalized = normalize_spec(normalized)

    binary = _ffmpeg_binary(ffmpeg)
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    frames = total_frames(normalized)
    command = [
        binary, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", "{}x{}".format(normalized["width"], normalized["height"]),
        "-r", str(normalized["fps"]), "-i", "-",
        "-an",
        "-vf", "setsar=1,format=yuv420p",
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
        "-r", str(normalized["fps"]),
        "-movflags", "+faststart",
        str(destination),
    ]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for index in range(frames):
            process.stdin.write(render_frame_rgb(normalized, index))
            if log and index and index % normalized["fps"] == 0:
                log("Code visual {}: {}s/{}s".format(
                    normalized["visual_type"],
                    int(index / normalized["fps"]),
                    int(round(normalized["duration"])),
                ))
        process.stdin.close()
    except Exception:
        process.kill()
        raise
    stderr = process.stderr.read().decode("utf-8", "replace")
    process.stderr.close()
    code = process.wait()
    if code != 0:
        raise RuntimeError(
            "FFmpeg failed to encode code visual {!r}: {}".format(
                normalized["visual_type"], stderr[-600:]
            )
        )
    return destination


def describe_visual(spec, *, scene_index=None, narration="", start=None, end=None, output_path=None):
    """Documentation record stored with the production files."""
    normalized = normalize_spec(spec)
    duration = float(normalized["duration"])
    start_value = float(start or 0.0)
    end_value = float(end) if end is not None else start_value + duration
    record = {
        "visual_type": normalized["visual_type"],
        "visual_label": VISUAL_TYPE_LABELS.get(normalized["visual_type"], normalized["visual_type"]),
        "purpose": normalized.get("purpose") or "",
        "data_source": normalized.get("data_source") or {},
        "rendering_params": {
            "width": normalized["width"],
            "height": normalized["height"],
            "fps": normalized["fps"],
            "duration": duration,
            "seed": normalized["seed"],
            "safe_area": [SAFE_TOP, SAFE_BOTTOM],
        },
        "generator": {
            "module": GENERATOR_MODULE,
            "component": "COMPONENTS[{}]".format(normalized["visual_type"]),
            "component_version": normalized["component_version"],
            "spec_hash": spec_hash(normalized),
            "spec": json.loads(_spec_signature(normalized)),
        },
        "timing": {
            "start": round(start_value, 3),
            "end": round(end_value, 3),
            "duration": round(duration, 3),
            "frame_count": total_frames(normalized),
        },
        "component_version": normalized["component_version"],
        "illustrative": bool(normalized["illustrative"]),
        "disclosure": normalized.get("disclosure") or "",
        "scene_index": scene_index,
        "narration_reference": str(narration or "")[:400],
        "output_path": str(output_path) if output_path else None,
        "synthetic": True,
        "is_archive_footage": False,
    }
    return record


def documentation_errors(record):
    """Fields a stored visual document must contain."""
    required = (
        "visual_type", "purpose", "data_source", "rendering_params", "generator",
        "timing", "component_version", "illustrative",
    )
    return [key for key in required if key not in (record or {})]


def render_scene_video(spec, output_path, duration, *, fps=DEFAULT_FPS, width=DEFAULT_WIDTH,
                       height=DEFAULT_HEIGHT, ffmpeg=None, preset="veryfast", crf="20", log=None):
    return render_visual_video(
        spec,
        output_path,
        duration=duration,
        fps=fps,
        width=width,
        height=height,
        ffmpeg=ffmpeg,
        preset=preset,
        crf=crf,
        log=log,
    )


def contact_sheet(specs, path, *, width=270, height=480, columns=4):
    """Small overview of several visuals, used by documentation and tests."""
    specs = list(specs or [])
    if not specs:
        raise ValueError("contact_sheet needs at least one spec")
    rows = int(math.ceil(len(specs) / float(columns)))
    sheet = Image.new("RGB", (columns * width, rows * height), (7, 10, 16))
    for index, spec in enumerate(specs):
        normalized = normalize_spec(spec)
        frame = render_frame(normalized, total_frames(normalized) // 2)
        thumb = frame.resize((width, height))
        sheet.paste(thumb, ((index % columns) * width, (index // columns) * height))
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(destination)
    return destination


__all__ = [
    "COMPONENT_VERSION",
    "COMPONENTS",
    "DEFAULT_DISCLOSURE",
    "DEFAULT_FPS",
    "DEFAULT_HEIGHT",
    "DEFAULT_WIDTH",
    "GENERATOR_MODULE",
    "PIL_AVAILABLE",
    "SAFE_BOTTOM",
    "SAFE_TOP",
    "VISUAL_TYPES",
    "VISUAL_TYPE_LABELS",
    "VisualRenderingUnavailable",
    "contact_sheet",
    "describe_visual",
    "documentation_errors",
    "frame_digest",
    "frame_progress",
    "normalize_spec",
    "render_frame",
    "render_frame_rgb",
    "render_scene_video",
    "render_still",
    "render_visual_video",
    "spec_hash",
    "total_frames",
    "validate_spec",
]
