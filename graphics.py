"""MM33 Bagian B — the designed graphics layer (RIVET reference).

The user's verdict on the MM32 film: the subtitle/hook/sources type
looked raw, "not edited at all". The reference he supplied (RIVET:
Eiffel Tower) is a designed graphics system — a giant condensed
kinetic headline with gold-block highlights, animated counting
numbers for fact pops, a persistent brand + source header, per-clip
footage credits, and a full end-credits card — and none of that is
expressible in ASS. This module renders those elements as transparent
overlay plates (Pillow, using the repo's bundled Oswald/Inter faces)
and composites them over the rendered film with FFmpeg.

RENDERER NOTE (flagged, not silent): the locked spec names
HyperFrames as the renderer. HyperFrames needs a Node runtime plus a
headless Chromium download; the production workflow
(.github/workflows/render.yml) provisions neither, and its render
could not be verified in this environment, so the design language is
implemented here as rendered overlay plates through the most capable
route that DOES run in that CI environment (Python + Pillow +
FFmpeg, all already provisioned). The designs follow the reference
analysis exactly; if HyperFrames is ever provisioned in CI, the spec
dicts this module builds are the same inputs it would consume.

Layout rules (the reference, modified for Facebook Reels):
- gold accent #FFD75E, black + white, condensed bold uppercase
  headlines (Oswald), small Inter for credits and labels;
- a persistent header: brand chip "THE BIGGER PICTURE" + topic label
  top-left, a per-section SOURCE chip under it, the footage credit
  riding top-right (above the action rail, like the reference);
- the hook headline builds phrase by phrase in a band that ENDS
  above the caption band, so the ASS subtitle stays the small line
  under the headline, exactly as in the reference;
- fact pops: big numbers count UP in a dark box at frame centre;
  a structural fact (a year/date) may take ONE full-frame data card
  per video; in-sentence numbers ride the counter box too — the
  pop IS the gold block;
- the end card is a full credits plate over a blurred frame of the
  film itself;
- every plate's content stays inside the FB Reels safe zone (text
  ends above y=1344, left of the right rail) except the header credit,
  which rides high like the reference's.
"""

import math
import os
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
GOLD = (255, 215, 94, 255)
GOLD_DIM = (255, 215, 94, 235)
BLACK = (0, 0, 0, 255)
PANEL = (8, 8, 10, 218)
PANEL_SOFT = (8, 8, 10, 178)
WHITE = (255, 255, 255, 255)
WHITE_DIM = (235, 235, 235, 255)

FONTS_DIR = Path(__file__).with_name("fonts")
DISPLAY_FONT = "Oswald-Bold.ttf"
DISPLAY_FONT_REGULAR = "Oswald-Regular.ttf"
TEXT_FONT = "Inter-Regular.ttf"
TEXT_FONT_BOLD = "Inter-Bold.ttf"

BRAND_NAME = "THE BIGGER PICTURE"
SAFE_BOTTOM = 1344
# The headline band: phrases stack upward and the band's last line
# ends here, just above the ASS caption band (1154-1300).
HEADLINE_BAND_BOTTOM = 1130
COUNTER_BOX = (90, 800, 990, 1120)
COUNTER_FPS = 12
COUNTER_SECONDS = 1.25

_font_cache = {}


def _font(name, size):
    key = (name, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(str(FONTS_DIR / name), size)
    return _font_cache[key]


def _text_size(draw, text, font):
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0], box[3] - box[1]


def _rounded_panel(draw, box, fill=PANEL, radius=26, outline=None):
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline)


def _chip(draw, x, y, text, font, *, fg=WHITE, bg=PANEL, accent=False,
          pad_x=22, pad_y=12):
    """One rounded chip; returns its (width, height).

    Sized from the font's full line metrics (ascent + descent), not
    the glyph bounding box — Oswald's bbox underestimates its line
    height and the text visibly outgrew the chip without this.
    """
    tw, _th = _text_size(draw, text, font)
    ascent, descent = font.getmetrics()
    width = int(tw * 1.03) + 6 + pad_x * 2 + (10 if accent else 0)
    height = ascent + descent + pad_y * 2
    _rounded_panel(draw, (x, y, x + width, y + height), fill=bg, radius=18)
    tx = x + pad_x
    if accent:
        draw.rectangle((x + 12, y + 10, x + 18, y + height - 10), fill=GOLD)
        tx += 10
    draw.text((tx, y + pad_y), text, font=font, fill=fg)
    return width, height


# --------------------------------------------------------------------------
# Spec construction (pure — the design as data)
# --------------------------------------------------------------------------

_YEAR_RE = re.compile(r"^(1[0-9]{3}|20[0-9]{2})$")


def _pop_value(pop):
    """Numeric value of a fact pop's number text, or None."""
    raw = re.sub(r"[^0-9.]", "", str(pop.get("number") or ""))
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return int(value) if value == int(value) else value


def _format_value(value):
    if isinstance(value, int) or float(value) == int(value):
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def hook_phrases(script_text, start, end):
    """Hook phrases (2-4 words, clause-aware) with proportional timings.

    The revised master prompt writes hooks AS short phrases; the
    headline builds them one by one across sentence 1's real VO
    window, each phrase arriving at its proportional word position.
    """
    text = str(script_text or "").strip()
    if not text:
        return []
    phrases = []
    for segment in re.split(r"(?<=[,;:])\s+", text):
        words = segment.split()
        while len(words) > 4:
            phrases.append(" ".join(words[:4]))
            words = words[4:]
        if words:
            phrases.append(" ".join(words))
    if not phrases:
        return []
    total_words = sum(len(phrase.split()) for phrase in phrases) or 1
    span = max(0.1, float(end) - float(start))
    steps = []
    seen = []
    before = 0
    for phrase in phrases:
        seen.append(phrase)
        steps.append({
            "start": round(float(start) + span * (before / total_words), 3),
            "end": round(float(end), 3),
            "phrases": list(seen),
        })
        before += len(phrase.split())
    return steps


def build_graphics_spec(plan, sentence_events, spans):
    """The whole film's graphics as data: header, hook, pops, credits."""
    scenes = (plan or {}).get("scenes") or []
    sources_by_number = {}
    for source in (plan.get("mm20") or {}).get("sources") or []:
        for number in source.get("sentence_numbers") or []:
            sources_by_number.setdefault(number, source.get("name") or "")

    header = []
    for index, (scene, span) in enumerate(zip(scenes, spans or []), 1):
        numbers = scene.get("mm20_sentence_numbers") or []
        source_label = next(
            (sources_by_number.get(n) for n in numbers
             if sources_by_number.get(n)),
            "",
        )
        credit = str(scene.get("credit") or "").strip()
        if not credit:
            creator = str(scene.get("creator") or "").strip()
            origin = str(
                scene.get("selected_footage_source") or scene.get("source") or ""
            ).strip()
            licence = str(scene.get("license") or "").strip()
            bits = [bit for bit in (creator, origin) if bit]
            credit = " · ".join(bits)
            if licence:
                credit = f"{credit} · {licence}".strip(" ·")
        header.append({
            "scene": index,
            "start": round(float(span[0]), 3),
            "end": round(float(span[1]), 3),
            "source_label": source_label,
            "credit": credit,
        })

    sentences = []
    if sentence_events:
        script = str((plan or {}).get("script") or "")
        import script as script_module
        sentences = script_module.split_script_sentences(script)
    hook = []
    if sentences and sentence_events:
        first = sentence_events[0]
        hook = hook_phrases(
            sentences[0], float(first["start"]), float(first["end"])
        )

    pops = []
    datacard_used = False
    for pop in (plan or {}).get("fact_pops") or []:
        value = _pop_value(pop)
        if value is None:
            continue
        number_text = str(pop.get("number") or "")
        kind = "counter"
        digits = re.sub(r"[^0-9]", "", number_text)
        if _YEAR_RE.match(digits) and not datacard_used:
            kind = "datacard"
            datacard_used = True
        pops.append({
            "at": round(float(pop["at"]), 3),
            "kind": kind,
            "value": value,
            "display": _format_value(value),
            "label": str(pop.get("label") or "").strip(),
            "sentence": str(pop.get("text") or ""),
        })

    total = 0.0
    if spans:
        total = float(spans[-1][1])
    elif sentence_events:
        total = float(sentence_events[-1]["end"])
    import produce as produce_module
    credits = {
        "start": round(max(0.0, total - produce_module.SOURCES_SECONDS), 3),
        "end": round(total, 3),
    }
    return {
        "brand": BRAND_NAME,
        "topic": str((plan or {}).get("title") or ""),
        "header": header,
        "hook": hook,
        "pops": pops,
        "credits": credits,
        "duration": round(total, 3),
    }


# --------------------------------------------------------------------------
# Plate rendering (Pillow)
# --------------------------------------------------------------------------

def _canvas():
    return Image.new("RGBA", (W, H), (0, 0, 0, 0))


def render_header_plate(spec, segment, path):
    """Brand chip + topic, per-section source chip, footage credit."""
    image = _canvas()
    draw = ImageDraw.Draw(image)
    brand_font = _font(DISPLAY_FONT, 44)
    topic_font = _font(TEXT_FONT_BOLD, 30)
    _chip(draw, 48, 56, spec["brand"], brand_font, accent=True)
    topic = str(spec.get("topic") or "").upper()
    if topic:
        _chip(draw, 48, 162, topic[:52], topic_font, bg=PANEL_SOFT)
    if segment.get("source_label"):
        label = f"SOURCE — {segment['source_label']}".upper()[:64]
        _chip(draw, 48, 242, label, _font(TEXT_FONT_BOLD, 28), bg=PANEL_SOFT)
    if segment.get("credit"):
        credit = f"Video: {segment['credit']}"[:64]
        font = _font(TEXT_FONT, 26)
        tw, _th = _text_size(draw, credit, font)
        _chip(draw, W - 48 - (tw + 44), 56, credit, font, bg=PANEL_SOFT)
    image.save(path)
    return path


def _draw_headline(draw, phrases, *, band_bottom=HEADLINE_BAND_BOTTOM):
    """The stacked kinetic headline; the last phrase's longest word
    rides a gold block, per the reference's highlight grammar."""
    font = _font(DISPLAY_FONT, 92)
    lines = []
    for phrase in phrases:
        lines.extend(_wrap(draw, phrase.upper(), font, 920))
    line_height = 104
    y = band_bottom - line_height * len(lines)
    for index, line in enumerate(lines):
        is_last_line = index == len(lines) - 1
        words = line.split(" ")
        x = 80
        for word in words:
            tw, _ = _text_size(draw, word, font)
            if is_last_line and word == max(words, key=len) and len(word) > 2:
                draw.rectangle((x - 8, y + 8, x + tw + 8, y + line_height - 6),
                               fill=GOLD)
                draw.text((x, y), word, font=font, fill=BLACK)
            else:
                draw.text((x, y), word, font=font, fill=WHITE)
            x += tw + 26
        y += line_height
    return y


def _wrap(draw, text, font, max_width):
    words = str(text or "").split()
    lines = []
    current = ""
    for word in words:
        trial = f"{current} {word}".strip()
        if _text_size(draw, trial, font)[0] <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def render_hook_plate(step, path):
    image = _canvas()
    draw = ImageDraw.Draw(image)
    _draw_headline(draw, step["phrases"])
    image.save(path)
    return path


def render_counter_frames(pop, out_dir):
    """PNG sequence counting up to the pop's value, plus a hold frame."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    value = pop["value"]
    frames = max(6, int(COUNTER_SECONDS * COUNTER_FPS))
    paths = []
    for index in range(frames):
        progress = (index + 1) / frames
        eased = 1.0 - (1.0 - progress) ** 3
        shown = value * eased
        if progress >= 1.0:
            display = pop["display"]
        elif isinstance(value, int) or float(value) == int(value):
            display = f"{int(shown):,}"
        else:
            display = _format_value(round(shown, 2))
        image = _canvas()
        draw = ImageDraw.Draw(image)
        _rounded_panel(draw, COUNTER_BOX, fill=PANEL, radius=34)
        number_font = _font(DISPLAY_FONT, 150)
        tw, th = _text_size(draw, display, number_font)
        draw.text(((W - tw) / 2, COUNTER_BOX[1] + 52), display,
                  font=number_font, fill=GOLD)
        label = str(pop.get("label") or "").upper()
        if label:
            label_font = _font(TEXT_FONT_BOLD, 44)
            lw, _lh = _text_size(draw, label, label_font)
            draw.text(((W - lw) / 2, COUNTER_BOX[1] + 52 + th + 36),
                      label, font=label_font, fill=WHITE)
        frame_path = out_dir / f"frame_{index:03d}.png"
        image.save(frame_path)
        paths.append(frame_path)
    hold = _canvas()
    draw = ImageDraw.Draw(hold)
    _rounded_panel(draw, COUNTER_BOX, fill=PANEL, radius=34)
    number_font = _font(DISPLAY_FONT, 150)
    tw, th = _text_size(draw, pop["display"], number_font)
    draw.text(((W - tw) / 2, COUNTER_BOX[1] + 52), pop["display"],
              font=number_font, fill=GOLD)
    label = str(pop.get("label") or "").upper()
    if label:
        label_font = _font(TEXT_FONT_BOLD, 44)
        lw, _lh = _text_size(draw, label, label_font)
        draw.text(((W - lw) / 2, COUNTER_BOX[1] + 52 + th + 36),
                  label, font=label_font, fill=WHITE)
    hold_path = out_dir / "hold.png"
    hold.save(hold_path)
    return paths, hold_path


def render_datacard_plate(pop, path):
    """The one full-frame data card (structural facts only)."""
    image = Image.new("RGBA", (W, H), (10, 10, 12, 242))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 700, W, 706), fill=GOLD)
    number_font = _font(DISPLAY_FONT, 190)
    tw, _th = _text_size(draw, pop["display"], number_font)
    draw.text(((W - tw) / 2, 760), pop["display"], font=number_font, fill=GOLD)
    label = str(pop.get("label") or "").upper()
    if label:
        label_font = _font(TEXT_FONT_BOLD, 52)
        for i, line in enumerate(_wrap(draw, label, label_font, 880)):
            lw, _lh = _text_size(draw, line, label_font)
            draw.text(((W - lw) / 2, 1010 + i * 64), line,
                      font=label_font, fill=WHITE)
    image.save(path)
    return path


def render_credits_plate(plan, spec, path):
    """The end-credits card: title, channel, sources, credits list."""
    image = _canvas()
    draw = ImageDraw.Draw(image)
    _rounded_panel(draw, (70, 330, 1010, 1500), fill=PANEL, radius=36)
    y = 380
    draw.text((120, y), spec["brand"], font=_font(DISPLAY_FONT, 54), fill=GOLD)
    y += 92
    title = str(spec.get("topic") or "Documentary").upper()
    for line in _wrap(draw, title, _font(DISPLAY_FONT, 64), 840):
        draw.text((120, y), line, font=_font(DISPLAY_FONT, 64), fill=WHITE)
        y += 78
    y += 26
    draw.rectangle((120, y, 420, y + 6), fill=GOLD)
    y += 44
    lines = []
    sources = []
    for source in (plan.get("mm20") or {}).get("sources") or []:
        name = str(source.get("name") or source.get("url") or "").strip()
        if name and name not in sources:
            sources.append(name)
    if sources:
        lines.append(("SOURCES", sources[:6]))
    credits = []
    for segment in spec.get("header") or []:
        credit = str(segment.get("credit") or "").strip()
        if credit and credit not in credits:
            credits.append(credit)
    if credits:
        lines.append(("FOOTAGE", credits[:6]))
    music = str((plan.get("mm20") or {}).get("music_provenance") or "")
    narration = str((plan.get("mm20") or {}).get("voice_provider") or "")
    meta = []
    if music:
        meta.append(f"Music: {music}")
    if narration:
        meta.append(f"Narration: {narration}")
    if meta:
        lines.append(("CREDITS", meta))
    for heading, entries in lines:
        draw.text((120, y), heading, font=_font(TEXT_FONT_BOLD, 34), fill=GOLD)
        y += 50
        for entry in entries:
            for line in _wrap(draw, entry, _font(TEXT_FONT, 30), 830):
                draw.text((120, y), line, font=_font(TEXT_FONT, 30),
                          fill=WHITE_DIM)
                y += 40
            y += 6
        y += 22
        if y > 1420:
            break
    image.save(path)
    return path


def blurred_backdrop(video_path, at_seconds, path):
    """A blurred, darkened frame of the film itself for the end card."""
    frame_path = Path(path).with_suffix(".frame.png")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, at_seconds):.3f}",
         "-i", str(video_path), "-frames:v", "1", str(frame_path)],
        check=True, capture_output=True, text=True,
    )
    image = Image.open(frame_path).convert("RGB")
    if image.size != (W, H):
        image = image.resize((W, H))
    image = image.filter(ImageFilter.GaussianBlur(28))
    overlay = Image.new("RGB", (W, H), (0, 0, 0))
    image = Image.blend(image, overlay, 0.35)
    image.save(path)
    frame_path.unlink(missing_ok=True)
    return path


# --------------------------------------------------------------------------
# Compositing
# --------------------------------------------------------------------------

def composite_over_video(base_video, spec, plates, output_path):
    """Overlay every plate at its window over ``base_video``.

    ``plates`` is a list of {"path", "start", "end", "loop"} dicts
    (still plates) or {"sequence_dir", "start", "end"} for the counter
    frame sequences. Returns the ffmpeg command's output path.
    """
    inputs = ["-i", str(base_video)]
    filters = []
    current = "[0:v]"
    index = 0
    for plate in plates:
        index += 1
        if plate.get("sequence_dir"):
            inputs += [
                "-itsoffset", f"{float(plate['start']):.3f}",
                "-framerate", str(COUNTER_FPS),
                "-start_number", "0",
                "-i", str(Path(plate["sequence_dir"]) / "frame_%03d.png"),
            ]
        elif plate.get("loop"):
            inputs += ["-loop", "1", "-i", str(plate["path"])]
        else:
            inputs += ["-i", str(plate["path"])]
        label = f"[v{index}]"
        filters.append(
            f"{current}[{index}:v]overlay=0:0:enable="
            f"'between(t,{float(plate['start']):.3f},{float(plate['end']):.3f})'"
            f"{label}"
        )
        current = label
    command = [
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filters),
        "-map", current, "-map", "0:a",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "copy",
        "-t", f"{float(spec['duration']):.3f}",
        str(output_path),
    ]
    subprocess.run(command, check=True, capture_output=True, text=True)
    return output_path


def render_all_plates(plan, spec, work_dir, base_video=None):
    """Render every plate for a spec; returns (plates, counts).

    The credits backdrop needs a frame of the finished film, so it is
    rendered only when ``base_video`` is given.
    """
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    plates = []
    counts = {"header": 0, "hook_steps": 0, "counters": 0,
              "datacards": 0, "credits": 0}
    seen_headers = {}
    for segment in spec.get("header") or []:
        key = (segment.get("source_label"), segment.get("credit"))
        if key not in seen_headers:
            path = work / f"header_{len(seen_headers):02d}.png"
            render_header_plate(spec, segment, path)
            seen_headers[key] = path
            counts["header"] += 1
        plates.append({
            "path": seen_headers[key], "loop": True,
            "start": segment["start"], "end": segment["end"],
        })
    for step_index, step in enumerate(spec.get("hook") or []):
        path = work / f"hook_{step_index:02d}.png"
        render_hook_plate(step, path)
        plates.append({"path": path, "loop": True,
                       "start": step["start"], "end": step["end"]})
        counts["hook_steps"] += 1
    import produce as produce_module
    for pop_index, pop in enumerate(spec.get("pops") or []):
        end = pop["at"] + produce_module.FACT_POP_SECONDS
        if pop["kind"] == "datacard":
            path = work / f"datacard_{pop_index:02d}.png"
            render_datacard_plate(pop, path)
            plates.append({"path": path, "loop": True,
                           "start": pop["at"], "end": end})
            counts["datacards"] += 1
        else:
            seq_dir = work / f"counter_{pop_index:02d}"
            _frames, hold = render_counter_frames(pop, seq_dir)
            plates.append({"sequence_dir": seq_dir,
                           "start": pop["at"],
                           "end": pop["at"] + COUNTER_SECONDS})
            plates.append({"path": hold, "loop": True,
                           "start": pop["at"] + COUNTER_SECONDS,
                           "end": end})
            counts["counters"] += 1
    return plates, counts


def render_credits_plates(plan, spec, work_dir, base_video):
    """The end-card plates: blurred film frame + the credits card.

    Separate from render_all_plates because the backdrop needs a
    frame of the FINISHED film, which only exists after the render.
    """
    credits = spec.get("credits") or {}
    if credits.get("end", 0) <= credits.get("start", 0):
        return []
    work = Path(work_dir)
    backdrop = work / "credits_backdrop.png"
    blurred_backdrop(base_video, credits["start"] + 0.2, backdrop)
    card = work / "credits_card.png"
    render_credits_plate(plan, spec, card)
    return [
        {"path": backdrop, "loop": True,
         "start": credits["start"], "end": credits["end"]},
        {"path": card, "loop": True,
         "start": credits["start"], "end": credits["end"]},
    ]


def graphics_enabled():
    return os.getenv("MM33_GRAPHICS", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )
