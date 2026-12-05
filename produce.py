"""MM20 Fase B — mode produce of the two-phase pipeline.

Flow: final clean script (+ optional operator VO recording) -> voice-over
timeline -> per-sentence footage -> edit -> render -> QC.

The human checkpoint lives between Fase A (``script.py``) and this
module: the operator edited the draft (their own jokes/pantun/signature) and
hands back the final clean text. This module never rewrites that text.

Design rules locked by the operator (2026-12-03 blueprint):

- The visual unit is the SENTENCE. Consecutive sentences that share one
  visual need (the Fase A plan marks them) form one group; footage is
  searched per group.
- Fallback ladder per group: exact footage -> generic on-topic footage
  (both inside ``main.fetch_footage``) -> a real, licensed, vision-verified
  still/diagram (``main.attach_reference_images``) -> sharing the neighbour
  group's clip (the uncovered group is merged into its neighbour). Code
  visuals are BANNED as filler: this module never calls the code-visual
  fallback, and it refuses to render while any scene carries one.
- The hook is the film's most striking approved footage under the opening
  question, not a text card. MM32: the question itself is a KINETIC
  overlay — its clause-chunked phrases appear one by one in Oswald
  inside sentence 1's own VO window, the last phrase in gold — never
  the old static text block.
- MM27: the MM25 3-panel stack for landscape groups was removed on
  the user's verdict (the stacked film felt like a downgrade). Every
  group uses the normal full-frame smart-crop edit again.
- Subtitles are 1-2 lines, synced to the VO, and live in the vertical
  safe zone: nothing sits in the bottom 30% of the frame or under the
  right-hand FB/YT action rail. The geometry is computed in this module
  and enforced by the MM20 QC gates below.
- MM32: chapter overlays are REMOVED (user order — nobody asked for
  them). In their place, FACT POPS: a numeric fact the narration
  speaks (a count, a span of years) pops kinetically at the moment it
  is spoken — the number first in gold Oswald, its short label after
  it — at most three per film, in the band the chapters vacated.
- A closing sources plate (ASS overlay in the final seconds) lists the
  research sources. No channel watermark, no playlist CTA: the script
  itself ends with the operator's exact comment CTA.
- Music follows the script MOOD: a bundled, licence-verified track from
  ``assets/music`` (see its LICENSES.md) is looped as the bed; without a
  mood the monolith's local synthesis remains the fallback.
- SFX (whooshes at cuts, hook impact, ducking) come from the existing
  sound-design stage inside ``main.render``.

Everything else — footage discovery, vision verification, licence gates,
the edit engine, the final mix and the standard QC — is the monolith's own
machinery, reused rather than reimplemented.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

import editor
import footage_queries
import graphics as graphics_module
import main
import script as script_module
import qc as qc_module
import reference_style
import timeline as timeline_module

COMMENT_CTA = script_module.COMMENT_CTA
MOODS = script_module.MOODS

# --------------------------------------------------------------------------
# Safe-zone geometry (1080x1920). The bottom 30% of a vertical frame is
# covered by the FB/YT app shell (like/comment buttons, channel name,
# title) and the right edge carries the action rail, so every in-video
# text block must end above y=1344 and left of x=930.
# --------------------------------------------------------------------------

CANVAS_W = 1080
CANVAS_H = 1920
BOTTOM_UI_LIMIT_Y = int(CANVAS_H * (1 - 0.30))  # 1344
RIGHT_RAIL_LIMIT_X = CANVAS_W - 150             # 930

CAPTION_FONT_SIZE = 58
CAPTION_MARGIN_L = 120
CAPTION_MARGIN_R = 170
CAPTION_MARGIN_V = 620
CAPTION_MAX_WORDS = 7
CAPTION_MAX_CHARS = 44
CAPTION_WRAP_CHARS = 24
CAPTION_MAX_LINES = 2

# MM32 FACT POPS (replacing the removed chapters): the pop sits in the
# band the chapter overlays vacated (950-1073) — above the caption band
# (1154-1300), below the sources plate (300-905), clear of both.
FACT_POP_FONT_SIZE = 64
FACT_POP_LABEL_FONT_SIZE = 34
FACT_POP_MARGIN_L = 56
FACT_POP_MARGIN_V = 950
FACT_POP_SECONDS = 1.9
FACT_POP_LABEL_DELAY = 0.35
FACT_POP_MAX_PER_FILM = 3
# Two pops keep at least one full sentence between them.
FACT_POP_MIN_SENTENCE_DISTANCE = 2
# ASS BGR for the hook/pops gold (#FFD75E) — the preview's accent.
GOLD_BGR = "5ED7FF"

SOURCES_FONT_SIZE = 44
# MM26: the sources plate moves up to y=300 so its worst-case box
# (300-905) clears both the fact-pop band (950-1073) and the caption
# band (1154-1300); at 700 it overlapped the captions' box on paper.
SOURCES_MARGIN_V = 300
SOURCES_WRAP_CHARS = 32
SOURCES_SECONDS = 3.0
SOURCES_MAX_LISTED = 5

MOVING_FOOTAGE_TARGET = 0.70
# Fase B renders the operator-approved script verbatim; its length is the
# operator's editorial choice, so the monolith's 70s format floor does not
# apply here. This floor only refuses stub renders (broken/empty VO).
MM20_MIN_VIDEO_DURATION = 20.0
# MM25 documentary pacing: the reference takes run long and calm; the
# vertical modification agreed in the ATM analysis is 4-8s shots, so
# Fase B plans ~4s shots where the monolith's default rhythm is 2.4s.
MM20_SHOT_SECONDS = 4.0

MUSIC_DIR = Path(__file__).with_name("assets") / "music"
MUSIC_TRACKS = {
    "tense": ("tense.mp3", "\"Distant Tension\" by Kevin MacLeod, CC BY 3.0 "
              "(Wikimedia Commons; bundled in assets/music)"),
    "mysterious": ("mysterious.mp3", "\"Ghost Dance\" by Kevin MacLeod, "
                   "CC BY 3.0 US (Wikimedia Commons; bundled in assets/music)"),
    "chill": ("chill.mp3", "\"Meditation Impromptu 01\" by Kevin MacLeod, "
              "CC BY 3.0 (Wikimedia Commons; bundled in assets/music)"),
    "classic": ("classic.mp3", "\"Clair de lune\" by Claude Debussy, public "
                "domain (Wikimedia Commons; bundled in assets/music)"),
    "wondrous": ("wondrous.mp3", "\"Stratosphere\" by Kevin MacLeod, "
                 "CC BY 3.0 US (Wikimedia Commons; bundled in assets/music)"),
}

_MEDIA_BUNDLE_KEYS = (
    "media_file", "media_source", "visual_type", "visual_status",
    "visual_reason", "visual_verification", "license_info",
    "license_reuse_confirmed", "credit", "reference_image",
    "reused_footage_from_scene", "cutaway_file", "footage_black_free_segments",
)


def _line_height(font_size):
    return int(round(font_size * 1.25))


def overlay_style_boxes():
    """Worst-case pixel boxes (x0, y0, x1, y1) of every MM20 text block."""
    caption_box = (
        CAPTION_MARGIN_L,
        CANVAS_H - CAPTION_MARGIN_V - CAPTION_MAX_LINES * _line_height(CAPTION_FONT_SIZE),
        CANVAS_W - CAPTION_MARGIN_R,
        CANVAS_H - CAPTION_MARGIN_V,
    )
    # MM32 fact pop: the gold number line plus its label line under it.
    fact_pop_box = (
        FACT_POP_MARGIN_L,
        FACT_POP_MARGIN_V,
        FACT_POP_MARGIN_L
        + int(30 * FACT_POP_LABEL_FONT_SIZE * 0.55),
        FACT_POP_MARGIN_V
        + _line_height(FACT_POP_FONT_SIZE)
        + _line_height(FACT_POP_LABEL_FONT_SIZE),
    )
    sources_width = int(SOURCES_WRAP_CHARS * SOURCES_FONT_SIZE * 0.55)
    sources_box = (
        (CANVAS_W - sources_width) // 2,
        SOURCES_MARGIN_V,
        (CANVAS_W + sources_width) // 2,
        # Title line plus each listed source wrapped onto at most 2 lines.
        SOURCES_MARGIN_V
        + (1 + 2 * SOURCES_MAX_LISTED) * _line_height(SOURCES_FONT_SIZE),
    )
    return {"captions": caption_box, "fact_pop": fact_pop_box, "sources": sources_box}


def _boxes_overlap(first, second):
    return (
        first[0] < second[2] and second[0] < first[2]
        and first[1] < second[3] and second[1] < first[3]
    )


def overlay_overlap_problems(boxes=None):
    """Pairs of text blocks whose boxes intersect (MM26).

    The MM25 safe-zone check validated each box against the zone but
    never against the OTHER boxes, so the chapter band could sit inside
    the caption band and pass — the shipped film shows the two texts
    garbling each other.
    """
    boxes = boxes or overlay_style_boxes()
    problems = []
    names = sorted(boxes)
    for position, name in enumerate(names):
        for other in names[position + 1:]:
            if _boxes_overlap(boxes[name], boxes[other]):
                problems.append(
                    f"{name} block {boxes[name]} overlaps the {other} "
                    f"block {boxes[other]}; co-occurring text would "
                    "garble."
                )
    return problems


def safe_zone_problems(boxes=None):
    """Validate text boxes against the FB/YT safe zone AND each other.

    Empty list = safe. MM26 adds the pairwise overlap check: two blocks
    can each be inside the safe zone and still collide with each other.
    """
    boxes = boxes or overlay_style_boxes()
    problems = []
    for name, (x0, y0, x1, y1) in boxes.items():
        if y1 > BOTTOM_UI_LIMIT_Y:
            problems.append(
                f"{name} block ends at y={y1}, inside the bottom UI band "
                f"(limit {BOTTOM_UI_LIMIT_Y})."
            )
        if x1 > RIGHT_RAIL_LIMIT_X:
            problems.append(
                f"{name} block reaches x={x1}, under the right action rail "
                f"(limit {RIGHT_RAIL_LIMIT_X})."
            )
        if x0 < 0 or y0 < 0:
            problems.append(f"{name} block starts off-canvas at ({x0}, {y0}).")
    problems.extend(overlay_overlap_problems(boxes))
    return problems


# --------------------------------------------------------------------------
# Plan construction: sentences -> sentence groups (the visual units)
# --------------------------------------------------------------------------

def group_sentences(sentences, package=None):
    """Group consecutive sentences that share one visual need.

    The Fase A package marks a sentence ``share_with_previous`` when it can
    ride on the previous sentence's clip; those sentences join the previous
    group. Without a package every sentence is its own group and the
    footage stage derives queries from the narration itself.
    """
    records = {}
    if package:
        records = {r["number"]: r for r in package.get("sentences", [])}
    groups = []
    for index, sentence in enumerate(sentences, 1):
        record = records.get(index, {})
        share = bool(record.get("share_with_previous")) and groups
        if share:
            groups[-1]["sentence_numbers"].append(index)
            groups[-1]["narration"] = (
                groups[-1]["narration"] + " " + sentence
            ).strip()
            continue
        visual = str(record.get("visual") or "").strip()
        # MM26: search and verification use the filmable normalisation
        # of the intent, never the raw stage direction. Packages written
        # before MM26 carry no search_visual, so it is recomputed here.
        # MM28: the recompute uses the same fallback as the parser, so a
        # diagram-only intent yields a narration-derived query here too
        # instead of an empty one.
        search_visual = str(record.get("search_visual") or "").strip()
        if not search_visual and visual:
            search_visual = script_module.search_visual_for(
                visual, sentence, topic=str(package.get("topic") or "")
            )
        groups.append({
            "sentence_numbers": [index],
            "narration": sentence,
            "visual": visual,
            "search_visual": search_visual,
            "source_name": str(record.get("source_name") or "").strip(),
            "source_url": str(record.get("source_url") or "").strip(),
        })
    return groups


def species_queries_for(group):
    """Latin-binomial footage queries for the species a group names.

    Archive catalogues tag organisms by scientific name, so when the
    narration or the filmable intent names a species the lexicon knows,
    "{Latin} footage" joins the group's own search phrases (MM26).
    """
    text = " ".join([
        str(group.get("narration") or ""),
        str(group.get("search_visual") or ""),
    ])
    queries = []
    for name in footage_queries.scientific_names_for(text):
        query = f"{name} footage"
        if query not in queries:
            queries.append(query)
    return queries


def build_plan(script, package=None, title=None, mood=None):
    """Build the monolith-compatible plan whose scenes are sentence groups."""
    clean = re.sub(r"\s+", " ", str(script or "")).strip()
    if not clean:
        raise RuntimeError("The final script is empty.")
    if not clean.rstrip().rstrip('"').endswith(COMMENT_CTA):
        raise RuntimeError(
            "The final script does not end with the exact comment CTA "
            f"({COMMENT_CTA!r}). Fase B produces the operator's text "
            "verbatim; fix the script's closing line first."
        )
    sentences = script_module.split_script_sentences(clean)
    groups = group_sentences(sentences, package)
    scenes = []
    cursor = 0
    for group in groups:
        # MM26: the primary query is the filmable search_visual, with
        # Latin-binomial species queries right behind it; the original
        # stage-direction intent is kept on the scene for audit only.
        # MM31: the group's query list is the query-craft ladder (exact
        # intent -> subject -> Latin -> action -> shot type -> habitat),
        # so the Latin rung MM26 added keeps its place inside a full
        # ladder instead of standing alone behind the primary.
        primary = main.strip_camera_directives(group["search_visual"])
        visual_queries = footage_queries.ladder_queries(
            primary,
            narration=group["narration"],
            visual=group["visual"],
        )
        if not visual_queries and primary:
            visual_queries = [primary]
        scenes.append({
            "narration": group["narration"],
            "visual_query": primary,
            "visual_queries": visual_queries,
            "mm20_visual_intent": group["visual"],
            "sentence_start": cursor,
            "mm20_sentence_numbers": group["sentence_numbers"],
            "mm20_source_name": group["source_name"],
            "mm20_source_url": group["source_url"],
        })
        cursor += len(group["sentence_numbers"])
    # MM32: no chapters are built, derived or accepted here — the user
    # ordered the chapter furniture out of Fase B entirely (overlays,
    # auto-derivation and the chapters.json input are all gone). The
    # plan deliberately carries no "chapters" key, so every downstream
    # reader (render SFX, QC) sees the feature as absent, not empty.
    resolved_title = (
        str(title or (package or {}).get("title") or "").strip()
        or "The Bigger Picture"
    )
    resolved_mood = str(mood or (package or {}).get("mood") or "").strip().lower()
    sources = []
    seen = set()
    for record in (package or {}).get("sentences", []):
        name = str(record.get("source_name") or "").strip()
        url = str(record.get("source_url") or "").strip()
        if not url:
            # Sentences without a factual claim carry a marker in
            # source_name ("No factual claim (CTA)." etc.) and no URL;
            # those markers are not sources and must never reach the
            # closing sources plate.
            continue
        key = url
        if key not in seen:
            seen.add(key)
            sources.append({"name": name, "url": url})
    plan = {
        "title": resolved_title,
        "topic": resolved_title,
        "script": clean,
        "hook": sentences[0] if sentences else "",
        "cta": {"text": COMMENT_CTA, "source": "mm20_operator_prompt"},
        "mood": resolved_mood,
        "scenes": scenes,
        "mm20": {
            "phase": "produce",
            "sentence_count": len(sentences),
            "sources": sources,
            "fact_check": (package or {}).get("fact_check"),
        },
    }
    return plan


# --------------------------------------------------------------------------
# User voice-over: transcription (Groq Whisper) + sentence alignment
# --------------------------------------------------------------------------

GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
WHISPER_MODEL = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3").strip()


def transcribe_audio(path, api_keys=None):
    """Transcribe a recording with Groq Whisper; returns the verbose JSON.

    Word-level timestamps are requested so caption timing follows the
    operator's real delivery instead of an estimate.
    """
    keys = list(api_keys if api_keys is not None else main.GROQ_KEYS)
    if not keys:
        raise RuntimeError(
            "A user voice-over was supplied but no GROQ_API_KEY is configured "
            "for Whisper transcription/alignment."
        )
    errors = []
    for key in keys:
        try:
            with open(path, "rb") as handle:
                response = requests.post(
                    GROQ_TRANSCRIPTION_URL,
                    headers={"Authorization": f"Bearer {key}"},
                    files={"file": (Path(path).name, handle)},
                    data={
                        "model": WHISPER_MODEL,
                        "response_format": "verbose_json",
                        "timestamp_granularities[]": ["word", "segment"],
                        "language": main.SCRIPT_LANGUAGE,
                    },
                    timeout=600,
                )
            if response.status_code == 200:
                return response.json()
            errors.append(f"HTTP {response.status_code}: {response.text[:200]}")
        except Exception as exc:  # network or file error: try the next key
            errors.append(str(exc)[:200])
    raise RuntimeError(
        "Groq Whisper transcription failed on every key: " + "; ".join(errors)
    )


def _norm_words(text):
    return re.findall(r"[a-z0-9']+", str(text or "").lower())


def align_transcript(sentences, transcript, total_duration):
    """Align script sentences to a Whisper transcript.

    Returns (sentence_events, sentence_word_events) in the exact shapes the
    monolith's VO stage produces: events carry absolute start/end, word
    events carry absolute offsets. Whisper word timestamps are preferred;
    segment timestamps and a proportional split are the fallbacks, so a
    transcript that only partly matches the script still yields a usable,
    monotonic timeline (the script text — never the transcript — is what
    gets subtitled and timed).
    """
    words = transcript.get("words") or []
    segments = transcript.get("segments") or []
    total_duration = float(total_duration or 0.0)

    units = []  # (start, end, [normalised words], [(word, start, end)])
    if words:
        for item in words:
            token = str(item.get("word") or "").strip()
            if not token:
                continue
            units.append((
                float(item.get("start") or 0.0),
                float(item.get("end") or 0.0),
                _norm_words(token),
                [(token, float(item.get("start") or 0.0),
                  float(item.get("end") or 0.0))],
            ))
    elif segments:
        for item in segments:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            units.append((
                float(item.get("start") or 0.0),
                float(item.get("end") or 0.0),
                _norm_words(text),
                [],
            ))

    sentence_events = []
    sentence_word_events = []
    cursor = 0
    previous_end = 0.0
    for sentence in sentences:
        target = _norm_words(sentence)
        if not target or cursor >= len(units):
            # No transcript left: proportional share of the remaining time.
            remaining = max(0.0, total_duration - previous_end)
            share = remaining / max(1, len(sentences) - len(sentence_events))
            start, end = previous_end, previous_end + max(0.4, share)
            marks = [
                {"text": m["text"], "offset": start + m["start"],
                 "duration": m["duration"]}
                for m in main._fallback_sentence_word_marks(sentence, end - start)
            ]
            sentence_events.append({"start": start, "end": end, "text": sentence})
            sentence_word_events.append(marks)
            previous_end = end
            continue
        accumulated = []
        consumed = []
        while cursor < len(units):
            unit = units[cursor]
            accumulated.extend(unit[2])
            consumed.append(unit)
            cursor += 1
            if len(accumulated) >= len(target):
                break
        start = max(previous_end, consumed[0][0])
        end = max(start + 0.3, consumed[-1][1])
        raw_marks = [entry for unit in consumed for entry in unit[3]]
        if raw_marks:
            relative = [
                {"text": token, "start": max(0.0, w_start - start),
                 "duration": max(0.05, w_end - w_start)}
                for token, w_start, w_end in raw_marks
            ]
            timed = main.caption_words_for_sentence(
                sentence, relative, end - start
            )
        else:
            timed = main._fallback_sentence_word_marks(sentence, end - start)
        marks = [
            {"text": m["text"], "offset": start + m["start"],
             "duration": m["duration"]}
            for m in timed
        ]
        sentence_events.append({"start": start, "end": end, "text": sentence})
        sentence_word_events.append(marks)
        previous_end = end
    return sentence_events, sentence_word_events


# --------------------------------------------------------------------------
# VO timeline (TTS or user recording) + MM20 captions
# --------------------------------------------------------------------------

def _ass_style_lines():
    lines = reference_style.caption_ass_header(main.CAPTION_STYLE)
    # Replace the monolith Default style with the MM20 safe-zone geometry.
    default_line = (
        f"Style: Default,{reference_style.CAPTION_FONT_FAMILY},"
        f"{CAPTION_FONT_SIZE},&H00FFFFFF,&H000000FF,&H00000000,&H64000000,"
        # MM27: Bold field 0 — Inter Regular captions, per the user's
        # "fontnya yg gak terlalu tebel" (size/outline/zone unchanged).
        f"0,0,0,0,100,100,1,0,1,3,1,2,"
        f"{CAPTION_MARGIN_L},{CAPTION_MARGIN_R},{CAPTION_MARGIN_V},1"
    )
    lines = [
        default_line if line.startswith("Style: Default,") else line
        for line in lines
    ]
    factpop_line = (
        f"Style: FactPop,{reference_style.DISPLAY_FONT_FAMILY},"
        f"{FACT_POP_FONT_SIZE},&H00FFFFFF,&H000000FF,&H00000000,&H64000000,"
        f"-1,0,0,0,100,100,1,0,1,3,1,7,"
        f"{FACT_POP_MARGIN_L},300,{FACT_POP_MARGIN_V},1"
    )
    sources_line = (
        f"Style: Sources,{reference_style.CAPTION_FONT_FAMILY},"
        f"{SOURCES_FONT_SIZE},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        # MM27: the sources plate is a caption-family style — regular too.
        f"0,0,0,0,100,100,1,0,3,1,0,8,120,170,{SOURCES_MARGIN_V},1"
    )
    insert_at = lines.index("[Events]")
    lines[insert_at:insert_at] = [
        reference_style.hook_style_line(main.CAPTION_STYLE),
        factpop_line,
        sources_line,
    ]
    return lines


def _wrap_caption_phrase(phrase):
    import textwrap

    wrapped = textwrap.wrap(
        phrase, width=CAPTION_WRAP_CHARS,
        break_long_words=False, break_on_hyphens=False,
    )
    return wrapped


# MM32 KINETIC HOOK (style A, the user's pick): the opening question is
# built phrase by phrase over the best footage — each clause-chunked
# phrase is its own Oswald event (fade + small rise) inside sentence
# 1's OWN voice-over window, and the last phrase turns gold. The old
# fixed [0.5, 5.4] static block is gone; sentence 1's captions are held
# for exactly its own window, because the hook phrases ARE its chunks
# shown large (MM26's no-duplication rule, generalised).
HOOK_BLOCK_CENTER_Y = 820
HOOK_RISE_PIXELS = 26
HOOK_FADE_IN_MS = 280
HOOK_FADE_OUT_MS = 260
HOOK_RISE_MS = 380


# MM31 caption chunking (edit/caption skill + the claude-shorts
# distillation): Fase B captions are segmented on CLAUSE boundaries, not
# by a greedy word count. A chunk wraps to at most two lines of about 32
# characters, a one-word orphan line is not allowed, and a short discourse
# fragment ("- instead,", "however,") is never split away from the clause
# it introduces. The monolith keeps its own grouping in main.py.
CAPTION_LINE_CHARS = 32
_CLAUSE_ENDINGS = (",", ";", ":", "—")
_FRAGMENT_WORDS = frozenset({
    "instead", "however", "meanwhile", "then", "so", "but", "and", "yet",
    "still", "now", "finally", "remarkably",
})


def _wrap_caption_lines(text):
    """Wrap text to <=2 lines of <=CAPTION_LINE_CHARS, or None if it
    cannot fit. The split point balances the two lines and never leaves
    a single-word line when the chunk has four or more words."""
    words = str(text).split()
    if not words:
        return []
    joined = " ".join(words)
    if len(joined) <= CAPTION_LINE_CHARS:
        return [joined]
    best = None
    for index in range(1, len(words)):
        first = " ".join(words[:index])
        second = " ".join(words[index:])
        if len(first) > CAPTION_LINE_CHARS or len(second) > CAPTION_LINE_CHARS:
            continue
        if len(words) >= 4 and (index == 1 or len(words) - index == 1):
            continue  # an orphan one-word line
        score = abs(len(first) - len(second))
        if best is None or score < best[0]:
            best = (score, [first, second])
    return best[1] if best else None


def _is_fragment(segment):
    plain = []
    for word in segment:
        cleaned = str(word["text"]).strip("—-").strip(",;:").lower()
        if cleaned:
            plain.append(cleaned)
    if not plain or len(plain) > 2:
        return False
    return (
        plain[-1] in _FRAGMENT_WORDS
        or str(segment[-1]["text"]).endswith(",")
    )


def _clause_segments(words):
    """Split one sentence's word events at clause punctuation.

    A fragment segment is carried into the clause that follows it; a
    trailing segment of two words or fewer joins the previous one.
    """
    segments = []
    current = []
    for word in words:
        current.append(word)
        text = str(word["text"])
        if text.endswith(_CLAUSE_ENDINGS) or text == "—":
            segments.append(current)
            current = []
    if current:
        segments.append(current)
    merged = []
    carry = []
    for segment in segments:
        candidate = carry + segment
        if _is_fragment(candidate):
            carry = candidate
            continue
        merged.append(candidate)
        carry = []
    if carry:
        if merged:
            merged[-1] = merged[-1] + carry
        else:
            merged.append(carry)
    if len(merged) >= 2 and len(merged[-1]) <= 2:
        merged[-2] = merged[-2] + merged[-1]
        merged.pop()
    return merged


def _fits_caption(word_list):
    text = " ".join(str(word["text"]) for word in word_list)
    return _wrap_caption_lines(text) is not None


def _split_long_segment(segment):
    """Split an over-long clause into the fewest fitting word chunks."""
    pieces = []
    rest = list(segment)
    while not _fits_caption(rest):
        best_index = None
        for index in range(2, len(rest)):
            if _fits_caption(rest[:index]):
                best_index = index
        if best_index is None:
            best_index = max(1, len(rest) // 2)
        pieces.append(rest[:best_index])
        rest = rest[best_index:]
    pieces.append(rest)
    return pieces


def caption_chunks_for_sentence(words):
    """Clause-aware caption chunks (word-event lists) for one sentence."""
    chunks = []
    current = []
    for segment in _clause_segments(words):
        if _fits_caption(current + segment):
            current = current + segment
            continue
        if current:
            chunks.append(current)
            current = []
        if _fits_caption(segment):
            current = list(segment)
            continue
        pieces = _split_long_segment(segment)
        chunks.extend(pieces[:-1])
        current = list(pieces[-1])
    if current:
        chunks.append(current)
    if (
        len(chunks) >= 2
        and len(chunks[-1]) <= 2
        and _fits_caption(chunks[-2] + chunks[-1])
    ):
        chunks[-2] = chunks[-2] + chunks[-1]
        chunks.pop()
    return chunks


def build_mm20_captions(sentence_word_events):
    """Write OUT/captions.ass with MM20 safe-zone geometry. Returns count."""
    lines = _ass_style_lines()
    events = 0
    for sentence_index, sentence_words in enumerate(sentence_word_events):
        # MM32: the kinetic hook owns sentence 1's own VO window (its
        # first word to its last), however long the operator's delivery
        # makes it — the fixed 5.4s window is gone with the static
        # block it belonged to.
        hook_end = None
        if sentence_index == 0 and sentence_words:
            hook_end = max(
                float(word["offset"]) + float(word["duration"])
                for word in sentence_words
            )
        for group in caption_chunks_for_sentence(sentence_words):
            start = group[0]["offset"]
            end = max(group[-1]["offset"] + group[-1]["duration"], start + 0.70)
            if hook_end is not None:
                # The hook phrases already show sentence 1, large; a
                # caption group fully inside the window is dropped, a
                # straddling group starts when the hook ends.
                if end <= hook_end:
                    continue
                start = max(start, hook_end)
            phrase = " ".join(str(item["text"]) for item in group)
            phrase = reference_style.format_caption_text(
                phrase, uppercase=main.CAPTION_STYLE["uppercase"]
            )
            # MM31: chunks are built to fit the two-line contract; the
            # phrase wrap is the same balanced wrap the chunker used.
            wrapped = _wrap_caption_lines(phrase) or _wrap_caption_phrase(phrase)
            text = r"\N".join(wrapped)
            text = text.replace("{", r"\{").replace("}", r"\}")
            lines.append(
                f"Dialogue: 0,{main.ass_time(start)},{main.ass_time(end)},"
                f"Default,,0,0,0,,{text}"
            )
            events += 1
    (main.OUT / "captions.ass").write_text("\n".join(lines), encoding="utf-8")
    return events


def hook_kinetic_events(sentence_word_events):
    """ASS dialogue lines for the MM32 kinetic hook (style A).

    Sentence 1's clause chunks (the MM31 chunker) become Oswald events
    that appear one after another inside sentence 1's own VO window:
    each phrase fades in with a small rise at its first word's offset
    and stays until the sentence ends, so the question visibly BUILDS
    over the hook footage; the last phrase is gold. Phrases stack
    downward from a block centred on HOOK_BLOCK_CENTER_Y, each wrapped
    with the caption wrap so no line outgrows the frame.
    """
    if not sentence_word_events or not sentence_word_events[0]:
        return []
    words = sentence_word_events[0]
    chunks = caption_chunks_for_sentence(words)
    if not chunks:
        return []
    sentence_end = max(
        float(word["offset"]) + float(word["duration"]) for word in words
    )
    font_size = max(40, int(main.CAPTION_STYLE.get("font_size", 66)) - 4)
    line_height = _line_height(font_size)
    wrapped_chunks = []
    for group in chunks:
        phrase = " ".join(str(item["text"]) for item in group)
        phrase = reference_style.format_caption_text(
            phrase, uppercase=main.CAPTION_STYLE["uppercase"]
        )
        wrapped = _wrap_caption_lines(phrase) or _wrap_caption_phrase(phrase)
        wrapped_chunks.append((group, wrapped))
    total_lines = sum(len(wrapped) for _group, wrapped in wrapped_chunks)
    block_top = HOOK_BLOCK_CENTER_Y - (total_lines * line_height) // 2
    events = []
    lines_before = 0
    last_index = len(wrapped_chunks) - 1
    for index, (group, wrapped) in enumerate(wrapped_chunks):
        start = max(0.1, float(group[0]["offset"]))
        y = block_top + lines_before * line_height
        lines_before += len(wrapped)
        text = r"\N".join(wrapped)
        text = text.replace("{", r"\{").replace("}", r"\}")
        tags = (
            r"{\an8\move(540," + str(y + HOOK_RISE_PIXELS) + ",540,"
            + str(y) + ",0," + str(HOOK_RISE_MS) + r")\fad("
            + str(HOOK_FADE_IN_MS) + "," + str(HOOK_FADE_OUT_MS) + ")"
        )
        if index == last_index:
            tags += r"\c&H" + GOLD_BGR + "&"
        tags += "}"
        events.append(
            f"Dialogue: 1,{main.ass_time(start)},{main.ass_time(sentence_end)},"
            f"Hook,,0,0,0,,{tags}{text}"
        )
    return events


def append_hook_events(sentence_word_events):
    """Append the kinetic hook events to captions.ass. Returns count."""
    events = hook_kinetic_events(sentence_word_events)
    if not events:
        return 0
    path = main.OUT / "captions.ass"
    lines = path.read_text(encoding="utf-8").splitlines()
    lines.extend(events)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(events)


# --------------------------------------------------------------------------
# MM32 FACT POPS: numeric facts from the narration, shown as they are
# spoken — the chapter overlays' replacement (user order).
# --------------------------------------------------------------------------

_NUMBER_CORE_WORDS = frozenset({
    "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
    "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
    "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
    "eighty", "ninety", "half", "quarter", "twice", "double",
})
_NUMBER_SCALE_WORDS = frozenset({
    "hundred", "thousand", "million", "billion",
})
_NUMBER_WORDS = _NUMBER_CORE_WORDS | _NUMBER_SCALE_WORDS
# Words that can never be part of a fact label: verbs, articles,
# conjunctions and pronouns end the label instead of joining it.
_LABEL_STOP_WORDS = frozenset({
    "a", "an", "the", "are", "is", "was", "were", "have", "has", "had",
    "can", "could", "will", "would", "shall", "should", "may", "might",
    "must", "that", "which", "who", "whom", "and", "but", "or", "to",
    "in", "on", "at", "for", "with", "from", "by", "as", "it", "its",
    "they", "them", "their", "this", "these", "those", "there", "here",
    "than", "then", "so", "if", "when", "while", "into", "per", "each",
    "every", "all", "more", "most", "many", "much", "almost", "nearly",
    "about", "around", "just", "only", "even", "still", "also", "now",
    "out", "up", "down", "off", "being", "been", "be", "do", "does",
    "did", "make", "makes", "made", "take", "takes", "live", "lives",
    "know", "knows", "known", "found", "called", "keep", "keeps",
    "become", "becomes", "became", "seem", "seems", "get", "gets",
})
_FACT_TOKEN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?%?|[A-Za-z']+")


def _fact_in_sentence(sentence):
    """The first numeric fact in one sentence, or None.

    Returns (number_text, label_text, char_offset): digits as written
    ("1,500", "90%") or the spoken number words ("half", "five hundred
    million"), plus up to three label words that follow the number
    ("species", "years", "of them"). A number WORD only counts with a
    label — "no one knows" is not a fact — while a bare digit year may
    stand alone.
    """
    tokens = [
        (match.group(0), match.start(), match.end())
        for match in _FACT_TOKEN_RE.finditer(str(sentence or ""))
    ]
    index = 0
    while index < len(tokens):
        token, start, _end = tokens[index]
        if token[0].isdigit():
            number, label_from = token, index + 1
        elif token.lower() in _NUMBER_WORDS:
            run = [token]
            cursor = index + 1
            while (
                cursor < len(tokens)
                and tokens[cursor][0].lower() in _NUMBER_WORDS
                and len(run) < 4
            ):
                run.append(tokens[cursor][0])
                cursor += 1
            lowered = [word.lower() for word in run]
            has_core = any(word in _NUMBER_CORE_WORDS for word in lowered)
            has_scale = any(word in _NUMBER_SCALE_WORDS for word in lowered)
            preceded = (
                index > 0 and tokens[index - 1][0].lower() in ("a", "an")
            )
            if not has_core and not (has_scale and preceded):
                index = cursor
                continue
            number, label_from = " ".join(run), cursor
        else:
            index += 1
            continue
        label_words = []
        if (
            label_from < len(tokens)
            and tokens[label_from][0].lower() == "of"
        ):
            # Partitive label: "half of them", "a quarter of all ants"
            # — the "of ..." phrase IS the label, two words exactly.
            label_words.append(tokens[label_from][0])
            if (
                label_from + 1 < len(tokens)
                and tokens[label_from + 1][0][0].isalpha()
            ):
                label_words.append(tokens[label_from + 1][0])
        else:
            cursor = label_from
            while cursor < len(tokens) and len(label_words) < 3:
                word, _wstart, wend = tokens[cursor]
                if (
                    not word[0].isalpha()
                    or word.lower() in _LABEL_STOP_WORDS
                    or word.lower() == "of"
                ):
                    break
                label_words.append(word)
                cursor += 1
                # A clause-ending punctuation right after the word
                # closes the label ("260 species, all drifting..."
                # -> "species").
                following = str(sentence)[wend:wend + 1]
                if following in ",.;:!?":
                    break
        label = " ".join(label_words)
        if not token[0].isdigit() and not label:
            index = label_from
            continue
        return number, label, start
    return None


def detect_fact_pops(sentences, sentence_events):
    """Fact pops for a film: at most FACT_POP_MAX_PER_FILM, spaced out.

    One pop per sentence at most, never on the hook sentence (the
    kinetic hook owns it), at least FACT_POP_MIN_SENTENCE_DISTANCE
    sentence indexes apart, in spoken order. Each pop's moment is the
    fact's proportional position inside its sentence's VO window.
    """
    pops = []
    last_sentence = None
    for index, sentence in enumerate(sentences, 1):
        if len(pops) >= FACT_POP_MAX_PER_FILM:
            break
        if index == 1 or index > len(sentence_events):
            continue
        if (
            last_sentence is not None
            and index - last_sentence < FACT_POP_MIN_SENTENCE_DISTANCE
        ):
            continue
        found = _fact_in_sentence(sentence)
        if not found:
            continue
        number, label, offset = found
        text = (number + " " + label).strip()
        if any(pop["text"].lower() == text.lower() for pop in pops):
            continue
        event = sentence_events[index - 1]
        start = float(event["start"])
        end = float(event["end"])
        fraction = offset / max(1, len(str(sentence)))
        pops.append({
            "sentence": index,
            "number": number,
            "label": label,
            "text": text,
            "at": round(start + fraction * max(0.0, end - start), 3),
        })
        last_sentence = index
    return pops


def fact_pop_events(plan):
    """ASS dialogue lines for the plan's fact pops (MM32).

    Kinetic in the hook's grammar, two stages: the number lands first
    (Oswald, gold), its label follows FACT_POP_LABEL_DELAY later
    (smaller, white, letterspaced); both hold until the pop ends.
    """
    events = []
    label_y = FACT_POP_MARGIN_V + _line_height(FACT_POP_FONT_SIZE) + 4
    for pop in plan.get("fact_pops") or []:
        at = float(pop["at"])
        end = at + FACT_POP_SECONDS
        number = str(pop["number"]).upper()
        number = number.replace("{", r"\{").replace("}", r"\}")
        number_tags = (
            r"{\an7\pos(" + str(FACT_POP_MARGIN_L) + ","
            + str(FACT_POP_MARGIN_V) + r")\fad(180,250)\c&H"
            + GOLD_BGR + "&}"
        )
        events.append(
            f"Dialogue: 1,{main.ass_time(at)},{main.ass_time(end)},"
            f"FactPop,,0,0,0,,{number_tags}{number}"
        )
        label = str(pop.get("label") or "").upper()
        if label:
            label = label.replace("{", r"\{").replace("}", r"\}")
            label_tags = (
                r"{\an7\pos(" + str(FACT_POP_MARGIN_L) + ","
                + str(label_y) + r")\fad(180,250)\fs"
                + str(FACT_POP_LABEL_FONT_SIZE) + r"\fsp6\c&HFFFFFF&}"
            )
            events.append(
                f"Dialogue: 1,{main.ass_time(at + FACT_POP_LABEL_DELAY)},"
                f"{main.ass_time(end)},FactPop,,0,0,0,,{label_tags}{label}"
            )
    return events


def sources_overlay_event(plan, total_duration):
    """ASS dialogue line for the closing sources plate, or None."""
    import textwrap

    sources = (plan.get("mm20") or {}).get("sources") or []
    names = []
    for source in sources:
        name = str(source.get("name") or source.get("url") or "").strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return None
    lines = ["SOURCES"]
    for name in names[:SOURCES_MAX_LISTED]:
        lines.extend(textwrap.wrap(
            name, width=SOURCES_WRAP_CHARS,
            break_long_words=False, break_on_hyphens=False,
        ) or [name])
    text = r"\N".join(lines).replace("{", r"\{").replace("}", r"\}")
    # MM25: the plate heading rides the Oswald display face via an inline
    # override tag; the source names stay in the Sources (Inter) style.
    # Substituted after the brace escaping so the tag itself stays raw.
    heading = (
        r"{\fn" + reference_style.DISPLAY_FONT_FAMILY + r"\b1}SOURCES{\r}"
    )
    text = text.replace("SOURCES", heading, 1)
    start = max(0.0, float(total_duration) - SOURCES_SECONDS)
    return (
        f"Dialogue: 1,{main.ass_time(start)},{main.ass_time(total_duration)},"
        f"Sources,,0,0,0,,{text}"
    )


def append_overlay_events(plan, sentence_events, total_duration):
    """Append fact-pop + sources overlays to captions.ass. Returns counts."""
    path = main.OUT / "captions.ass"
    lines = path.read_text(encoding="utf-8").splitlines()
    facts = fact_pop_events(plan)
    lines.extend(facts)
    sources_event = sources_overlay_event(plan, total_duration)
    if sources_event:
        lines.append(sources_event)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "fact_pops": len(plan.get("fact_pops") or []),
        "fact_pop_events": len(facts),
        "sources_frame": bool(sources_event),
    }


# ---------------------------------------------------------------------------
# MM33 Bagian B — the designed graphics layer takes over the hook, the
# fact pops and the sources frame from ASS. The ASS events for those
# three elements are removed from captions.ass (the captions themselves
# stay, shrunk to the small line under the headline, as in the RIVET
# reference), the plates are composited after the render, and any
# failure falls back to the ASS path with the reason on the record.
# ---------------------------------------------------------------------------

_GRAPHICS_ASS_STYLES = ("Hook", "FactPop", "Sources")
GRAPHICS_CAPTION_FONT_SIZE = 40


def strip_graphics_replaced_ass_events():
    """Remove the Hook/FactPop/Sources dialogue lines from captions.ass."""
    path = main.OUT / "captions.ass"
    lines = path.read_text(encoding="utf-8").splitlines()
    kept = [
        line for line in lines
        if not (
            line.startswith("Dialogue:")
            and any(f",{style}," in line for style in _GRAPHICS_ASS_STYLES)
        )
    ]
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return len(lines) - len(kept)


def shrink_caption_style_for_graphics():
    """Shrink the ASS Default caption to the reference's subtitle line."""
    path = main.OUT / "captions.ass"
    text = path.read_text(encoding="utf-8")

    def _shrunk(match):
        parts = match.group(0).split(",")
        if len(parts) > 2:
            parts[2] = str(GRAPHICS_CAPTION_FONT_SIZE)
        return ",".join(parts)

    updated = re.sub(r"Style: Default,[^\n]*", _shrunk, text, count=1)
    path.write_text(updated, encoding="utf-8")
    return updated != text


def _write_vo_reports(script, sentence_events, total_duration, voice_info):
    sentences = script_module.split_script_sentences(script)
    timing = {
        "sentences": sentence_events,
        "total_duration": total_duration,
        "voice_provider": voice_info["provider"],
        "voice": voice_info["voice"],
        "voice_model": voice_info["model"],
        "language": main.SCRIPT_LANGUAGE,
        "speechify_used": voice_info["provider"] == "Speechify",
        "mm20_user_voiceover": voice_info["provider"] == "User recording",
    }
    Path("timing.json").write_text(
        json.dumps(timing, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    manifest = {
        "provider": voice_info["provider"],
        "speechify_used": voice_info["provider"] == "Speechify",
        "voice": voice_info["voice"],
        "model": voice_info["model"],
        "language": main.SCRIPT_LANGUAGE,
        "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "script_words": len(script.split()),
        "narration_duration": round(float(total_duration), 3),
        "cta": {
            "text": COMMENT_CTA,
            "is_final_sentence": script.rstrip().endswith(COMMENT_CTA),
        },
        "total_duration": round(float(total_duration), 3),
        "audio_files": [str(main.OUT / "voiceover.wav"),
                        str(main.OUT / "voiceover.mp3")],
        "sentences": [
            {
                "index": index,
                "start": round(float(event["start"]), 3),
                "duration": round(float(event["end"]) - float(event["start"]), 3),
                "text": sentence,
            }
            for index, (event, sentence) in enumerate(
                zip(sentence_events, sentences), 1
            )
        ],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (main.OUT / "voiceover_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    main.PIPELINE_STATE["voice_provider"] = voice_info["provider"]
    main.PIPELINE_STATE["voice"] = voice_info["voice"]
    main.PIPELINE_STATE["voice_model"] = voice_info["model"]


def build_vo_timeline(script, user_audio=None):
    """Produce voiceover.wav/mp3, captions and timing for the final script.

    Returns (sentence_events, total_duration, voice_info). With a user
    recording the audio is the operator's own voice, transcribed for
    alignment; without one, the monolith's Speechify-first / Edge-fallback
    generators run under the same fail-closed policy as the monolith.
    """
    sentences = script_module.split_script_sentences(script)
    if not sentences:
        raise RuntimeError("The final script contains no speakable sentences.")
    main.OUT.mkdir(parents=True, exist_ok=True)

    if user_audio:
        source = Path(user_audio)
        if not source.is_file():
            raise RuntimeError(f"User voice-over file not found: {source}")
        main.run([
            "ffmpeg", "-y", "-i", str(source),
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
            str(main.OUT / "voiceover.wav"),
        ])
        main.run([
            "ffmpeg", "-y", "-i", str(main.OUT / "voiceover.wav"),
            "-c:a", "libmp3lame", "-b:a", "192k",
            str(main.OUT / "voiceover.mp3"),
        ])
        total_duration = main.ffprobe_duration(main.OUT / "voiceover.wav")
        main.validate_voice_audio(main.OUT / "voiceover.wav", total_duration)
        transcript = transcribe_audio(main.OUT / "voiceover.wav")
        sentence_events, sentence_word_events = align_transcript(
            sentences, transcript, total_duration
        )
        voice_info = {
            "provider": "User recording",
            "voice": "operator",
            "model": f"Groq Whisper {WHISPER_MODEL} (alignment only)",
        }
        caption_events = build_mm20_captions(sentence_word_events)
        voice_info["hook_events"] = append_hook_events(sentence_word_events)
        _write_vo_reports(script, sentence_events, total_duration, voice_info)
        print(
            f"User voice-over aligned: {total_duration:.2f}s, "
            f"{len(sentence_events)} sentence(s), {caption_events} caption event(s)."
        )
        return sentence_events, total_duration, voice_info

    for pattern in ("tts_*.wav", "tts_*.mp3", "tts_*_speechify_raw.wav", "gap_*.wav"):
        for stale in main.OUT.glob(pattern):
            stale.unlink(missing_ok=True)
    allow_fallback = os.getenv("ALLOW_VOICE_FALLBACK", "").strip().lower() in (
        "1", "true", "yes", "on"
    )
    if main.SPEECHIFY_KEYS:
        try:
            sentence_word_events, sentence_events, wav_parts = (
                main._generate_speechify_parts(sentences)
            )
            voice_info = {
                "provider": "Speechify",
                "voice": main.SPEECHIFY_VOICE_USED or main.SPEECHIFY_VOICE_ID
                         or "catalog-default",
                "model": main.SPEECHIFY_MODEL,
            }
        except Exception as exc:
            for pattern in ("tts_*.wav", "tts_*.mp3",
                            "tts_*_speechify_raw.wav", "gap_*.wav"):
                for stale in main.OUT.glob(pattern):
                    stale.unlink(missing_ok=True)
            if not allow_fallback:
                raise RuntimeError(
                    "Speechify voice-over failed and no other provider may "
                    "be substituted automatically (set ALLOW_VOICE_FALLBACK=1 "
                    "for a local test only). Original error: "
                    + str(exc)[:600]
                ) from exc
            sentence_word_events, sentence_events, wav_parts = (
                main._generate_edge_parts(sentences)
            )
            voice_info = {"provider": "Edge TTS fallback",
                          "voice": main.VOICE, "model": "edge-tts"}
    else:
        sentence_word_events, sentence_events, wav_parts = (
            main._generate_edge_parts(sentences)
        )
        voice_info = {"provider": "Edge TTS fallback (Speechify not configured)",
                      "voice": main.VOICE, "model": "edge-tts"}

    ending = main._create_silence(main.OUT / "ending_hold.wav", main.ENDING_HOLD)
    if ending:
        wav_parts.append(ending)
    total_duration = sum(main.ffprobe_duration(part) for part in wav_parts)
    concat = main.OUT / "voice_concat.txt"
    concat.write_text(
        "".join(f"file '{part.resolve()}'\n" for part in wav_parts),
        encoding="utf-8",
    )
    main.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat),
        "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
        str(main.OUT / "voiceover.wav"),
    ])
    main.run([
        "ffmpeg", "-y", "-i", str(main.OUT / "voiceover.wav"),
        "-c:a", "libmp3lame", "-b:a", "192k", str(main.OUT / "voiceover.mp3"),
    ])
    main.validate_voice_audio(main.OUT / "voiceover.wav", total_duration)
    caption_events = build_mm20_captions(sentence_word_events)
    voice_info["hook_events"] = append_hook_events(sentence_word_events)
    _write_vo_reports(script, sentence_events, total_duration, voice_info)
    print(
        f"VO timeline ready: {total_duration:.2f}s via {voice_info['provider']}, "
        f"{caption_events} caption event(s)."
    )
    return sentence_events, total_duration, voice_info


# --------------------------------------------------------------------------
# Footage coverage: stills tier + neighbour merging + hook selection
# --------------------------------------------------------------------------

def attach_stills_for_uncovered(plan):
    """Tier 3 of the ladder: a real licensed still for uncovered groups.

    ``main.attach_reference_images`` only considers scenes that carry a
    code-visual plan (the monolith invents a diagram there first). MM20
    bans code visuals, so each uncovered scene gets a temporary marker
    purely so the same verified-still machinery will look at it; the
    marker is removed again immediately afterwards, whether or not a
    still was accepted, and never reaches the editor or QC.
    """
    marked = []
    for index, scene in enumerate(plan.get("scenes") or [], 1):
        if not scene.get("media_file") and not scene.get("code_visual"):
            scene["code_visual"] = {
                "title": scene.get("visual_query") or scene.get("narration", ""),
                "mm20_still_probe": True,
            }
            marked.append(index)
    if not marked:
        return {"attached": 0, "checked": 0, "probed_scenes": []}
    try:
        result = main.attach_reference_images(plan)
    finally:
        for index in marked:
            scene = plan["scenes"][index - 1]
            marker = scene.get("code_visual")
            if isinstance(marker, dict) and marker.get("mm20_still_probe"):
                scene.pop("code_visual", None)
                scene.pop("code_visual_documentation", None)
    return {**result, "probed_scenes": marked}


def merge_uncovered_groups(plan):
    """Tier 4 of the ladder: an uncovered group rides on its neighbour.

    The uncovered group's sentences are folded into the nearest covered
    group (previous first, else next), so the neighbour's verified clip
    spans them. Returns the merge records; raises when nothing is covered
    at all — MM20 has no generated-visual safety net by design.
    """
    scenes = plan.get("scenes") or []
    covered = [bool(scene.get("media_file")) for scene in scenes]
    if scenes and not any(covered):
        raise RuntimeError(
            "No sentence group could be covered by footage or a licensed "
            "still. MM20 does not substitute generated visuals; the run "
            "stops here instead of shipping an invented film."
        )
    merges = []
    index = 0
    while index < len(scenes):
        if covered[index]:
            index += 1
            continue
        target = index - 1 if index > 0 and covered[index - 1] else None
        if target is None:
            for ahead in range(index + 1, len(scenes)):
                if covered[ahead]:
                    target = ahead
                    break
        host = scenes[target]
        guest = scenes[index]
        host["narration"] = (host["narration"] + " " + guest["narration"]).strip()
        host["mm20_sentence_numbers"] = sorted(
            (host.get("mm20_sentence_numbers") or [])
            + (guest.get("mm20_sentence_numbers") or [])
        )
        host.setdefault("mm20_merged_groups", []).append({
            "sentence_numbers": guest.get("mm20_sentence_numbers") or [],
            "visual_query": guest.get("visual_query", ""),
        })
        merges.append({
            "sentences": guest.get("mm20_sentence_numbers") or [],
            "into_group_sentences": host["mm20_sentence_numbers"],
        })
        del scenes[index]
        del covered[index]
    cursor = 0
    for scene in scenes:
        scene["sentence_start"] = cursor
        cursor += len(scene.get("mm20_sentence_numbers") or [1])
    return merges


# --------------------------------------------------------------------------
# MM33 context veto (Bagian A) + cutaway assignment (Bagian C)
# --------------------------------------------------------------------------

CUTAWAY_THRESHOLD_SECONDS = 8.0


def _candidate_label(candidate):
    source = candidate.get("source")
    ident = candidate.get("id")
    if source and ident:
        return f"{source}:{ident}"
    return str(candidate.get("file") or "unknown")


def _scene_candidates(scene):
    """The group's checked-candidate queue: winner first, then the
    verified best-of alternates in confidence order (MM33 Bagian A)."""
    winner = {
        "file": scene.get("media_file"),
        "source": scene.get("source") or scene.get("selected_footage_source"),
        "id": None,
        "confidence": (scene.get("visual_verification") or {}).get("confidence"),
        "origin": "winner",
    }
    alternates = [
        {**alt, "origin": "alternate"}
        for alt in (scene.get("footage_best_of") or {}).get("alternates") or []
    ]
    return [winner] + alternates


def _context_frames_for(path, is_still):
    if not path:
        return []
    if is_still:
        try:
            return [Path(path).read_bytes()]
        except OSError:
            return []
    try:
        return main.extract_vision_frames(path, frame_count=5)
    except Exception:
        return []


def _promote_alternate(scene, alt):
    """Make a verified best-of alternate the group's clip, honestly.

    The alternate was relevance-verified in the same fetch pass; its
    own provenance (source, licence, verdict) replaces the vetoed
    winner's, and the promotion is recorded on the scene.
    """
    scene["media_file"] = alt.get("file")
    scene["visual_type"] = "footage"
    scene["selected_footage_source"] = alt.get("source")
    scene["selected_footage_url"] = alt.get("page_url", "")
    scene["source"] = alt.get("source")
    scene["creator"] = alt.get("creator")
    scene["page_url"] = alt.get("page_url", "")
    scene["license"] = alt.get("license", "")
    scene["license_info"] = alt.get("license_info")
    scene["license_reuse_confirmed"] = bool(alt.get("license_reuse_confirmed"))
    scene["visual_verification"] = {
        "status": "approved",
        "method": f"{alt.get('vision_provider')} Vision",
        "provider": alt.get("vision_provider"),
        "confidence": alt.get("confidence"),
        "reason": (
            str(alt.get("vision_reason") or "")
            + " | Promoted from the verified best-of pool after the "
              "MM33 context veto removed the original winner."
        ),
        "query": alt.get("query"),
        "frames": [],
        "frame_count": 0,
    }
    scene["context_veto_promotion"] = {
        "promoted": _candidate_label(alt),
        "confidence": alt.get("confidence"),
    }


def _clear_scene_media(scene):
    """Strip a vetoed group's media so the fallback ladder takes over."""
    for key in _MEDIA_BUNDLE_KEYS:
        scene.pop(key, None)
    for key in (
        "selected_footage_source", "selected_footage_url", "source",
        "creator", "page_url", "license", "footage_best_of",
    ):
        scene.pop(key, None)


def _new_context_state():
    return {
        "veto_log": [],
        "checks_performed": 0,
        "unchecked": [],
        "promotions": [],
        "cleared": [],
        "checks_by_group": {},
        "vetoed_files": {},
    }


def run_context_veto_stage(plan, kinds=("footage",), state=None, check_fn=None):
    """MM33 Bagian A: the dedicated context check with a full veto.

    For every group of the requested kinds, the winner is checked by
    ONE dedicated vision call (logo/watermark + clip context +
    confidence). A dirty verdict vetoes the candidate and the next
    verified alternate is checked, up to the per-group cap of
    ``main.CONTEXT_CHECK_CANDIDATE_CAP`` checks; a group whose
    candidates all fail is cleared so the stills tier / neighbour
    merge takes over. A checker outage (no provider returns a usable
    verdict) never vetoes and never clears: the group is flagged
    unchecked and the run's quality is degraded by the caller.
    """
    state = state if state is not None else _new_context_state()
    check = check_fn or main.check_clip_context
    cap = main.CONTEXT_CHECK_CANDIDATE_CAP
    for scene in plan.get("scenes") or []:
        if scene.get("reused_footage_from_scene") is not None:
            # The clip is a neighbour's, already checked at its owner.
            continue
        is_still = scene.get("visual_type") == "reference_image"
        if ("reference_image" if is_still else "footage") not in kinds:
            continue
        if not scene.get("media_file"):
            continue
        numbers = list(scene.get("mm20_sentence_numbers") or [])
        key = ",".join(str(number) for number in numbers)
        required = main.required_context_for_text(scene.get("narration") or "")
        candidates = _scene_candidates(scene)
        if is_still:
            candidates = candidates[:1]
        resolved = False
        for candidate in candidates:
            if state["checks_by_group"].get(key, 0) >= cap:
                break
            frames = _context_frames_for(candidate.get("file"), is_still)
            context = check(frames) if frames else None
            if context is None:
                state["unchecked"].append({
                    "sentences": numbers,
                    "clip": _candidate_label(candidate),
                    "stage": "still" if is_still else "footage",
                    "reason": "the dedicated context checker returned "
                              "no usable verdict on any provider",
                })
                resolved = "unchecked"
                break
            state["checks_performed"] += 1
            state["checks_by_group"][key] = (
                state["checks_by_group"].get(key, 0) + 1
            )
            reason = main.context_veto_reason(required, context)
            if reason is None:
                if candidate.get("origin") == "alternate":
                    _promote_alternate(scene, candidate)
                    state["promotions"].append({
                        "sentences": numbers,
                        "promoted": _candidate_label(candidate),
                        "confidence": candidate.get("confidence"),
                    })
                resolved = True
                break
            state["vetoed_files"].setdefault(key, []).append(
                candidate.get("file")
            )
            state["veto_log"].append({
                "sentences": numbers,
                "clip": _candidate_label(candidate),
                "file": candidate.get("file"),
                "stage": "still" if is_still else "footage",
                "reason": reason,
                "required_context": required,
                "clip_context": context.get("scene_context"),
                "checker_confidence": context.get("confidence"),
                "checker_provider": context.get("provider"),
            })
        if not resolved:
            _clear_scene_media(scene)
            state["cleared"].append(numbers)
    return state


def group_vo_seconds(scene, sentence_events):
    """The group's spoken duration: its sentences' VO windows summed."""
    numbers = set(scene.get("mm20_sentence_numbers") or [])
    total = 0.0
    for number, event in enumerate(sentence_events or [], 1):
        if number in numbers:
            try:
                total += float(event["end"]) - float(event["start"])
            except (TypeError, ValueError, KeyError):
                continue
    return total


def assign_cutaways(plan, sentence_events, state=None, check_fn=None):
    """MM33 Bagian C: a second clip for every group spoken over 8s.

    The cutaway candidate is a verified best-of runner-up that must
    ALSO pass the dedicated context check (counted against the same
    per-group cap and veto log as Bagian A). Without a clean runner-up
    the group keeps one clip — the editor alternates distant ranges of
    it — and the record flags the group so QC and the report say so.
    """
    state = state if state is not None else _new_context_state()
    check = check_fn or main.check_clip_context
    cap = main.CONTEXT_CHECK_CANDIDATE_CAP
    records = []
    for position, scene in enumerate(plan.get("scenes") or [], 1):
        seconds = group_vo_seconds(scene, sentence_events)
        if seconds <= CUTAWAY_THRESHOLD_SECONDS:
            continue
        if scene.get("visual_type") == "reference_image":
            continue
        if not scene.get("media_file"):
            continue
        numbers = list(scene.get("mm20_sentence_numbers") or [])
        key = ",".join(str(number) for number in numbers)
        required = main.required_context_for_text(scene.get("narration") or "")
        vetoed = set(state["vetoed_files"].get(key) or [])
        chosen = None
        for alt in (scene.get("footage_best_of") or {}).get("alternates") or []:
            if alt.get("file") == scene.get("media_file"):
                continue
            if alt.get("file") in vetoed:
                continue
            if state["checks_by_group"].get(key, 0) >= cap:
                break
            frames = _context_frames_for(alt.get("file"), False)
            context = check(frames) if frames else None
            if context is None:
                state["unchecked"].append({
                    "sentences": numbers,
                    "clip": _candidate_label(alt),
                    "stage": "cutaway",
                    "reason": "the dedicated context checker returned "
                              "no usable verdict on any provider",
                })
                break
            state["checks_performed"] += 1
            state["checks_by_group"][key] = (
                state["checks_by_group"].get(key, 0) + 1
            )
            reason = main.context_veto_reason(required, context)
            if reason is None:
                chosen = alt
                break
            state["vetoed_files"].setdefault(key, []).append(alt.get("file"))
            vetoed.add(alt.get("file"))
            state["veto_log"].append({
                "sentences": numbers,
                "clip": _candidate_label(alt),
                "file": alt.get("file"),
                "stage": "cutaway",
                "reason": reason,
                "required_context": required,
                "clip_context": context.get("scene_context"),
                "checker_confidence": context.get("confidence"),
                "checker_provider": context.get("provider"),
            })
        if chosen is not None:
            scene["cutaway_file"] = chosen.get("file")
            records.append({
                "scene": position,
                "sentences": numbers,
                "vo_seconds": round(seconds, 3),
                "status": "second_clip",
                "cutaway": _candidate_label(chosen),
            })
        else:
            records.append({
                "scene": position,
                "sentences": numbers,
                "vo_seconds": round(seconds, 3),
                "status": "same_clip_range_jump",
                "note": "no context-clean verified runner-up; the "
                        "editor alternates distant ranges of the same "
                        "clip and QC flags this group",
            })
    plan["mm33_cutaways"] = records
    return records


def apply_hook_swap(plan):
    """Open the film on its most striking approved footage.

    The first group speaks the hook question — a thematic line with no
    specific factual visual — so the group's clip is swapped with the
    highest-confidence approved footage clip in the film. Both clips keep
    their own verification and licence records (the records travel with
    the media), and the swap is recorded on the plan for the QC report.
    Returns the swap record or None.

    MM26 adjacency rules: candidates are ranked by confidence, but a
    candidate is skipped when the swap would put the same clip into two
    neighbouring groups — either because the candidate group itself
    neighbours the hook group while another group reuses the hook
    group's clip, or because a group neighbouring the candidate reuses
    the hook group's clip (exactly how the MM25 film ended up showing
    one jellyfish clip across scenes 3-4: scene 4 had reused scene 1's
    clip, and the swap then moved that clip into scene 3). A swap that
    can only be satisfied adjacently still happens — the hook matters —
    but the record carries ``adjacent`` so QC reports it honestly.
    """
    scenes = plan.get("scenes") or []
    if len(scenes) < 2:
        return None

    def confidence(scene):
        verification = scene.get("visual_verification") or {}
        if verification.get("status") != "approved":
            return None
        if scene.get("visual_type") == "reference_image":
            return None
        value = verification.get("confidence")
        return float(value) if isinstance(value, (int, float)) else None

    ranked = sorted(
        (
            (confidence(scene), index)
            for index, scene in enumerate(scenes)
            if confidence(scene) is not None
        ),
        key=lambda pair: (-pair[0], pair[1]),
    )
    if not ranked or ranked[0][1] == 0:
        # No approved footage at all, or the hook group already opens
        # on the film's best clip: nothing to swap.
        return None
    # Groups that will keep playing group 1's original clip after the
    # swap: any scene that reused scene 1's footage.
    hook_clip_holders = {
        index
        for index, scene in enumerate(scenes)
        if scene.get("reused_footage_from_scene") == 1
    }

    def creates_adjacent_repeat(candidate):
        if candidate in hook_clip_holders:
            return True
        return any(
            abs(holder - candidate) == 1 for holder in hook_clip_holders
        )

    best_index = best_value = None
    forced_adjacent = False
    for value, index in ranked:
        if index == 0:
            continue
        if creates_adjacent_repeat(index):
            continue
        best_index, best_value = index, value
        break
    if best_index is None:
        for value, index in ranked:
            if index != 0:
                best_index, best_value = index, value
                forced_adjacent = creates_adjacent_repeat(index)
                break
    if best_index is None:
        return None
    first, best = scenes[0], scenes[best_index]
    for key in _MEDIA_BUNDLE_KEYS:
        first[key], best[key] = best.get(key), first.get(key)
        if first[key] is None:
            first.pop(key, None)
        if best[key] is None:
            best.pop(key, None)
    record = {
        "from_group": best_index + 1,
        "confidence": best_value,
        "hook_sentences": list(first.get("mm20_sentence_numbers") or []),
        "donor_sentences": list(best.get("mm20_sentence_numbers") or []),
        "adjacent": bool(forced_adjacent),
        "note": "Hook group opens on the film's highest-confidence approved "
                "clip; verification and licence records travel with the media.",
    }
    plan.setdefault("mm20", {})["hook_swap"] = record
    return record


# MM27: the MM25/MM26 3-panel stack (assign_panel_layouts and its
# donor re-verification) was removed on the user's verdict — the
# MM26 film felt like a downgrade. Landscape groups use the normal
# full-frame smart-crop edit again.


# --------------------------------------------------------------------------
# MM20 quality gates
# --------------------------------------------------------------------------

def mm20_quality_gates(plan, captions_path):
    """Sentence-level gates the scene-based QC cannot express.

    Returns {"checks": [...], "summary": {...}} in the qc report's idiom:
    each check is pass/warn/fail. The moving-footage target is the
    operator's agreed quality bar — missing it degrades the film, it
    does not fail it; a code visual or an unsafe subtitle position is a
    defect and fails.
    """
    scenes = plan.get("scenes") or []
    total_sentences = int((plan.get("mm20") or {}).get("sentence_count") or 0)
    moving = 0
    still = 0
    relevant = 0
    hook_swap = (plan.get("mm20") or {}).get("hook_swap")
    # After a hook swap, two groups play each other's clips: their sentences
    # are moving footage but were not verified against their own visual
    # intent, so they are reported separately, never as sentence-verified.
    swapped = set()
    if hook_swap:
        swapped = set(hook_swap.get("hook_sentences") or []) | set(
            hook_swap.get("donor_sentences") or []
        )
    swapped_sentences = len(swapped)
    code_visual_scenes = [
        index for index, scene in enumerate(scenes, 1) if scene.get("code_visual")
    ]
    for scene in scenes:
        numbers = scene.get("mm20_sentence_numbers") or []
        count = len(numbers)
        if scene.get("visual_type") == "reference_image":
            still += count
        elif scene.get("media_file"):
            moving += count
        verification = scene.get("visual_verification") or {}
        if verification.get("status") == "approved":
            relevant += sum(1 for number in numbers if number not in swapped)
    ratio = (moving / float(total_sentences)) if total_sentences else 0.0

    checks = []

    def add(name, status, detail):
        checks.append({"check": name, "status": status, "detail": detail})

    # MM31: a Fase B film must carry a real SFX layer. The check only
    # applies when the plan records the events (older/hand-built plans
    # without the key are not failed retroactively); a recorded but empty
    # list means the render produced no sound design and fails.
    if "sfx_events" in plan:
        sfx_events = plan.get("sfx_events") or []
        add(
            "mm20_sfx_events_present",
            "pass" if sfx_events else "fail",
            f"{len(sfx_events)} synthesised SFX event(s) in the mix",
        )
    add(
        "mm20_moving_footage_share",
        "pass" if ratio >= MOVING_FOOTAGE_TARGET else "warn",
        f"{moving}/{total_sentences} sentences on moving footage "
        f"({ratio:.0%}; target {MOVING_FOOTAGE_TARGET:.0%}), "
        f"{still} on licensed stills",
    )
    add(
        "mm20_per_sentence_relevance",
        "pass" if total_sentences and relevant >= total_sentences - swapped_sentences
        else "warn",
        f"{relevant}/{total_sentences} sentences carry a vision verdict "
        f"recorded against their own visual intent"
        + (f"; {swapped_sentences} ride the hook swap" if swapped_sentences else ""),
    )
    add(
        "mm20_no_code_visuals",
        "fail" if code_visual_scenes else "pass",
        "no generated visuals in the cut"
        if not code_visual_scenes
        else f"code visuals present in groups {code_visual_scenes}",
    )
    problems = safe_zone_problems()
    add(
        "mm20_subtitle_safe_zone",
        "fail" if problems else "pass",
        "all text blocks clear the bottom 30% band and the right rail"
        if not problems else "; ".join(problems),
    )
    captions_text = ""
    if captions_path and Path(captions_path).is_file():
        captions_text = Path(captions_path).read_text(encoding="utf-8")
    caption_lines_over = 0
    for line in captions_text.splitlines():
        if line.startswith("Dialogue:") and ",Default," in line:
            text = line.split(",,", 1)[-1]
            if text.count(r"\N") + 1 > CAPTION_MAX_LINES:
                caption_lines_over += 1
    add(
        "mm20_caption_line_count",
        "warn" if caption_lines_over else "pass",
        f"{caption_lines_over} caption event(s) exceed {CAPTION_MAX_LINES} lines"
        if caption_lines_over else f"every caption event fits {CAPTION_MAX_LINES} lines",
    )
    # MM33 Bagian B: when the graphics layer was applied, the pops
    # and the sources frame live on rendered plates, not in the ASS.
    graphics_applied = (
        (plan.get("mm33_graphics") or {}).get("status") == "applied"
    )
    has_sources_frame = ",Sources," in captions_text or graphics_applied
    add(
        "mm20_sources_frame_present",
        "pass" if has_sources_frame else "warn",
        "closing sources plate is in the cut"
        if ",Sources," in captions_text
        else "closing credits card rendered in the MM33 graphics layer"
        if graphics_applied
        else "no sources plate (no sources recorded on the plan)",
    )
    # MM32 FACT POPS: when the plan carries pops, the cut must carry
    # their events (number + label = two events per pop).
    fact_pops = plan.get("fact_pops") or []
    if fact_pops and graphics_applied:
        add(
            "mm20_fact_pops_present",
            "pass",
            f"{len(fact_pops)} fact pop(s) rendered in the MM33 "
            "graphics layer (animated counters / data card): "
            + ", ".join(str(pop.get("text")) for pop in fact_pops),
        )
    elif fact_pops:
        found = captions_text.count(",FactPop,")
        expected = sum(
            2 if pop.get("label") else 1 for pop in fact_pops
        )
        add(
            "mm20_fact_pops_present",
            "pass" if found >= expected else "warn",
            f"{found}/{expected} fact-pop events in the cut for "
            f"{len(fact_pops)} pop(s): "
            + ", ".join(str(pop.get("text")) for pop in fact_pops),
        )
    # MM32 MOTION GRAMMAR: the edit plan's shots ride on the plan after
    # the render (run_produce_phase loads edit_plan.json). The variety
    # is a metric; an adjacent repeat is a hard FAIL — the grammar's
    # one unforgivable sin is the same move twice in a row.
    edit_shots = plan.get("edit_shots") or []
    move_variety = None
    adjacent_repeats = None
    if edit_shots:
        moves = [str(shot.get("motion") or "") for shot in edit_shots]
        move_variety = len({move for move in moves if move})
        adjacent_repeats = sum(
            1 for first, second in zip(moves, moves[1:]) if first == second
        )
        add(
            "mm20_adjacent_move_repeat",
            "fail" if adjacent_repeats else "pass",
            f"{adjacent_repeats} adjacent shot pair(s) repeat a camera "
            f"move; {move_variety} distinct move(s) across "
            f"{len(moves)} shot(s)",
        )
    # MM26: the same clip in two neighbouring groups — via the reuse
    # fallback, the hook swap, or a forced adjacent borrow — is an
    # honest warning, never silently absorbed.
    adjacent_reuse = []
    for position, scene in enumerate(scenes):
        source_scene = scene.get("reused_footage_from_scene")
        if (
            source_scene is not None
            and abs(int(source_scene) - (position + 1)) == 1
        ):
            adjacent_reuse.append(
                f"scene {position + 1} reuses neighbouring scene "
                f"{source_scene}'s clip"
            )
        elif scene.get("adjacent_reuse_forced"):
            adjacent_reuse.append(
                f"scene {position + 1} had to borrow its neighbour's clip"
            )
    hook_swap = (plan.get("mm20") or {}).get("hook_swap") or {}
    if hook_swap.get("adjacent"):
        adjacent_reuse.append(
            "the hook swap placed a clip beside another group playing it"
        )
    add(
        "mm20_no_adjacent_clip_reuse",
        "warn" if adjacent_reuse else "pass",
        "; ".join(adjacent_reuse)
        if adjacent_reuse else
        "no clip appears in two neighbouring groups",
    )
    # MM33 Bagian A: the dedicated context checker's own evidence.
    # checks_performed == 0 on a real plan means the checker never
    # fired — a FAIL, because that is exactly how MM32's gate died
    # silently. Unchecked groups (checker outage) are a warning here;
    # the runner turns them into a degraded quality status.
    context_state = plan.get("mm33_context") or {}
    if context_state:
        performed = int(context_state.get("checks_performed") or 0)
        vetoes = len(context_state.get("veto_log") or [])
        unchecked = context_state.get("unchecked") or []
        add(
            "mm33_context_checks_performed",
            "pass" if performed > 0 else "fail",
            f"{performed} dedicated context check(s) performed, "
            f"{vetoes} veto(es) logged"
            + (
                f"; {len(unchecked)} group(s) could not be checked "
                "(checker outage) and are flagged"
                if unchecked else ""
            ),
        )
    # MM33 Bagian C: no group spoken over 8s may be cut from one
    # continuous range of a single clip.
    cutaway_records = plan.get("mm33_cutaways") or []
    if cutaway_records:
        problems = []
        flagged = []
        shots_by_scene = {}
        for shot in edit_shots:
            shots_by_scene.setdefault(shot.get("scene"), []).append(shot)
        for record in cutaway_records:
            scene_shots = shots_by_scene.get(record.get("scene")) or []
            sources = {shot.get("source") for shot in scene_shots}
            if record.get("status") == "second_clip":
                if edit_shots and len(sources) < 2:
                    problems.append(
                        f"scene {record.get('scene')} planned a "
                        "cutaway but the edit used a single source"
                    )
            else:
                flagged.append(record.get("scene"))
                ranges = sorted(
                    (
                        float(shot.get("in_point") or 0),
                        float(shot.get("source_end") or 0),
                    )
                    for shot in scene_shots
                )
                if len(ranges) > 1 and all(
                    nxt[0] <= prev[1] + 0.05
                    for prev, nxt in zip(ranges, ranges[1:])
                ):
                    problems.append(
                        f"scene {record.get('scene')} is spoken over "
                        "8s and cut from one continuous range of a "
                        "single clip"
                    )
        add(
            "mm33_cutaway_groups",
            "fail" if problems else "pass",
            "; ".join(problems)
            if problems else
            f"{len(cutaway_records)} group(s) over 8s intercut or "
            "range-jumped"
            + (
                f"; scene(s) {flagged} flagged same-clip range jump"
                if flagged else ""
            ),
        )
    summary = {
        "sentences": total_sentences,
        "moving_footage_sentences": moving,
        "still_sentences": still,
        "moving_footage_ratio": round(ratio, 3),
        "moving_footage_target": MOVING_FOOTAGE_TARGET,
        "sentence_verified": relevant,
        "hook_swap_sentences": swapped_sentences,
        "code_visual_groups": code_visual_scenes,
        # MM32: fact pops and motion grammar, reported as facts.
        "fact_pops": {
            "count": len(fact_pops),
            "texts": [str(pop.get("text")) for pop in fact_pops],
        },
        "move_variety": move_variety,
        "adjacent_move_repeats": adjacent_repeats,
        # MM33: context veto + cutaway evidence, as facts.
        "context_checks_performed": int(
            context_state.get("checks_performed") or 0
        ),
        "context_vetoes": len(context_state.get("veto_log") or []),
        "context_unchecked_groups": len(context_state.get("unchecked") or []),
        "cutaway_groups": len(cutaway_records),
        "cutaway_second_clip": sum(
            1 for record in cutaway_records
            if record.get("status") == "second_clip"
        ),
    }
    return {"checks": checks, "summary": summary}


# --------------------------------------------------------------------------
# Phase runner
# --------------------------------------------------------------------------

def music_for_mood(mood):
    """(track path, provenance) for a MOOD word, or (None, None)."""
    entry = MUSIC_TRACKS.get(str(mood or "").strip().lower())
    if not entry:
        return None, None
    path = MUSIC_DIR / entry[0]
    if not path.is_file():
        return None, None
    return path, entry[1]


def run_produce_phase(script, out_dir, package=None, user_audio=None,
                      title=None, mood=None):
    """Run Fase B end to end inside ``out_dir``. Returns the produce report."""
    work = Path(out_dir)
    work.mkdir(parents=True, exist_ok=True)
    previous_cwd = os.getcwd()
    os.chdir(work)
    try:
        plan = build_plan(
            script, package=package, title=title, mood=mood,
        )
        Path("plan.json").write_text(
            json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        main.start_pipeline_stage("mm20_voiceover")
        sentence_events, total_duration, voice_info = build_vo_timeline(
            plan["script"], user_audio=user_audio
        )
        main.finish_pipeline_stage()
        # MM32: when the kinetic hook events were written into the
        # captions, the render must NOT add the monolith's static hook
        # block on top of them.
        if voice_info.get("hook_events"):
            plan.setdefault("mm20", {})["kinetic_hook"] = True

        main.start_pipeline_stage("mm20_footage_per_sentence")
        main.fetch_footage(plan)
        # MM33 Bagian A: the dedicated context veto runs on the fetched
        # winners (and their best-of alternates) BEFORE the stills
        # tier, so a group cleared by the veto can still win a still;
        # the stills it attaches are then context-checked themselves,
        # and a vetoed still falls to the neighbour merge below.
        context_state = run_context_veto_stage(plan, kinds=("footage",))
        stills = attach_stills_for_uncovered(plan)
        run_context_veto_stage(
            plan, kinds=("reference_image",), state=context_state
        )
        plan["mm33_context"] = context_state
        merges = merge_uncovered_groups(plan)
        if any(scene.get("code_visual") for scene in plan["scenes"]):
            raise RuntimeError(
                "A code visual survived the fallback ladder; MM20 refuses "
                "to render generated filler."
            )
        main.ensure_every_scene_has_a_visual_source(plan)
        hook_swap = apply_hook_swap(plan)
        # MM33 Bagian C: groups spoken over 8s get a context-checked
        # second clip (or an honestly flagged same-clip range jump).
        cutaways = assign_cutaways(
            plan, sentence_events, state=context_state
        )
        Path("plan.json").write_text(
            json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        main.finish_pipeline_stage()

        spans = main.scene_durations(plan, sentence_events, total_duration)
        # MM32 FACT POPS: detected from the script's own sentences and
        # timed against the real VO windows; the render reads them off
        # the plan for the fact_hit SFX cues.
        plan["fact_pops"] = detect_fact_pops(
            script_module.split_script_sentences(plan["script"]),
            sentence_events,
        )
        # MM33 Bagian B: build the designed graphics layer (plates for
        # the header, the hook headline, the fact-pop counters and the
        # data card) BEFORE the render burns its ASS content. If the
        # plates build, the graphics layer owns those three elements
        # and their ASS events are stripped; any failure leaves the
        # ASS path untouched and says so in the report.
        graphics_state = {
            "status": "disabled", "engine": "pil-plates", "elements": {},
        }
        graphics_spec = None
        graphics_plates = []
        if graphics_module.graphics_enabled():
            try:
                graphics_spec = graphics_module.build_graphics_spec(
                    plan, sentence_events, spans
                )
                graphics_plates, graphics_counts = (
                    graphics_module.render_all_plates(
                        plan, graphics_spec, Path("graphics")
                    )
                )
                graphics_state = {
                    "status": "planned", "engine": "pil-plates",
                    "elements": graphics_counts,
                }
            except Exception as exc:  # noqa: BLE001 - visible fallback
                graphics_spec = None
                graphics_plates = []
                graphics_state = {
                    "status": "fallback_ass", "engine": "pil-plates",
                    "elements": {}, "error": str(exc)[:300],
                }
                print(
                    "MM33 graphics layer could not be built "
                    f"({exc}); the ASS overlays stay."
                )
        plan["mm33_graphics"] = graphics_state
        if graphics_spec is not None:
            removed = strip_graphics_replaced_ass_events()
            shrink_caption_style_for_graphics()
            print(
                "MM33 graphics layer planned: "
                f"{graphics_state['elements']} (removed {removed} ASS "
                "overlay events; captions shrunk to the subtitle line)."
            )
            overlays = {
                "fact_pops": len(plan.get("fact_pops") or []),
                "fact_pop_events": 0,
                "sources_frame": False,
                "graphics": True,
            }
        else:
            overlays = append_overlay_events(
                plan, sentence_events, total_duration
            )

        track_path, track_provenance = music_for_mood(plan.get("mood"))
        if track_path:
            os.environ["MM20_MUSIC_FILE"] = str(track_path.resolve())
        # MM31: the closing sting lands on the sources card; MM32:
        # render() derives the soft fact_hit cues from plan["fact_pops"].
        plan["sfx_cues"] = {
            "closing_start": max(0.0, float(total_duration) - SOURCES_SECONDS)
        }
        try:
            main.start_pipeline_stage("mm20_render")
            main.render(plan, sentence_events, total_duration,
                        min_duration=MM20_MIN_VIDEO_DURATION,
                        shot_seconds=MM20_SHOT_SECONDS)
            main.finish_pipeline_stage()
        finally:
            os.environ.pop("MM20_MUSIC_FILE", None)

        if graphics_spec is not None:
            # The credits backdrop needs a frame of the finished film,
            # so the end card is rendered and the whole layer is
            # composited only now. A failure here keeps the rendered
            # film and flags the layer — never a silent downgrade.
            try:
                credit_plates = graphics_module.render_credits_plates(
                    plan, graphics_spec, Path("graphics"), "documentary.mp4"
                )
                graphics_module.composite_over_video(
                    "documentary.mp4", graphics_spec,
                    graphics_plates + credit_plates,
                    "documentary_graphics.mp4",
                )
                shutil.copyfile(
                    "documentary.mp4", "documentary_pre_graphics.mp4"
                )
                shutil.move("documentary_graphics.mp4", "documentary.mp4")
                graphics_state["status"] = "applied"
                graphics_state["elements"]["credits"] = 1
                print("MM33 graphics layer composited over the film.")
            except Exception as exc:  # noqa: BLE001 - flagged, not silent
                graphics_state["status"] = "composite_failed"
                graphics_state["error"] = str(exc)[:300]
                print(
                    "MM33 graphics compositing failed "
                    f"({exc}); the film ships without the layer."
                )
            plan["mm33_graphics"] = graphics_state

        # MM31: the timeline and the reports carry the SFX events the
        # render ACTUALLY mixed (build_sfx_track writes them out), not a
        # reconstructed list - the old timeline invented an impact plus
        # per-span whooshes whether or not synthesis had run.
        sfx_events = []
        sfx_events_path = main.OUT / "sfx_events.json"
        if sfx_events_path.is_file():
            try:
                loaded = json.loads(sfx_events_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    sfx_events = loaded
            except (OSError, ValueError):
                sfx_events = []
        plan["sfx_events"] = sfx_events

        # MM32: the motion-grammar gates judge the edit the render
        # actually planned, so its shots are loaded back onto the plan.
        edit_plan_path = main.OUT / "edit_plan.json"
        if edit_plan_path.is_file():
            try:
                edit_plan = json.loads(
                    edit_plan_path.read_text(encoding="utf-8")
                )
                plan["edit_shots"] = edit_plan.get("shots") or []
                plan["edit_summary"] = edit_plan.get("summary") or {}
            except (OSError, ValueError):
                pass

        timeline = timeline_module.build_timeline(
            plan, spans, sentence_events, total_duration,
            fps=main.FPS, width=main.W, height=main.H,
            captions_path=main.OUT / "captions.ass",
            music={"path": main.OUT / "music_bed.wav",
                   "gain_db": (
                       main.PIPELINE_STATE.get("audio_relative") or {}
                   ).get("music_gain_db", main.MUSIC_GAIN_DB)}
            if (main.OUT / "music_bed.wav").is_file() else None,
            sfx={"path": main.OUT / "sfx_track.wav",
                 "events": sfx_events},
            transition="crossfade" if main.CINEMATIC_EDIT else "cut",
            output_dir=str(main.OUT),
        )
        timeline_module.save_timeline(timeline, "timeline.json")

        main.start_pipeline_stage("mm20_quality_control")
        qc_report = qc_module.run_qc(
            "documentary.mp4", plan, total_duration,
            captions_path=str(main.OUT / "captions.ass"),
            timeline=timeline,
            fps=main.FPS,
            output_dir=str(main.OUT),
            sample_interval=main.QC_SAMPLE_INTERVAL_SECONDS,
            closing_cta_text=COMMENT_CTA,
            min_duration=MM20_MIN_VIDEO_DURATION,
        )
        gates = mm20_quality_gates(plan, main.OUT / "captions.ass")
        qc_report["mm20"] = gates
        # MM31 COLOR GRADING + SFX metrics in the QC report: the grade
        # the render recorded, and the real SFX event count.
        qc_report["grade"] = {
            "applied": bool(main.PIPELINE_STATE.get("grade_applied")),
            "look": main.PIPELINE_STATE.get("grade_look"),
        }
        if isinstance(qc_report.get("audio"), dict):
            qc_report["audio"]["sfx_events"] = len(sfx_events)
        gate_statuses = {c["check"]: c["status"] for c in gates["checks"]}
        if any(status == "fail" for status in gate_statuses.values()):
            qc_report["quality_status"] = "fail"
            qc_report["status"] = "fail"
        elif (
            gate_statuses.get("mm20_moving_footage_share") == "warn"
            and qc_report["quality_status"] == "pass"
        ):
            qc_report["quality_status"] = "degraded"
        # MM33 Bagian A.6: groups the context checker could not judge
        # (every provider silent) degrade the film — the failure must
        # never pass silently the way the MM32 gate did.
        if context_state.get("unchecked") and (
            qc_report["quality_status"] == "pass"
        ):
            qc_report["quality_status"] = "degraded"
        qc_module.write_qc_report(qc_report)

        music_provenance = (
            f"Music bed: {track_provenance}."
            if track_provenance else reference_style.MUSIC_BED_PROVENANCE
        )
        copyright_report = reference_style.build_copyright_report(
            plan, main.SCRIPT_LANGUAGE, voice_info["provider"], music_provenance
        )
        reference_style.write_copyright_report(
            "copyright_report.json", copyright_report
        )
        main.finish_pipeline_stage()

        report = {
            "title": plan["title"],
            "mood": plan.get("mood"),
            "duration": round(float(total_duration), 3),
            "sentences": plan["mm20"]["sentence_count"],
            "groups": len(plan["scenes"]),
            "voice": voice_info,
            "music_track": str(track_path) if track_path else None,
            "music_provenance": track_provenance,
            # MM33 Bagian D: the relative gains the render actually
            # applied, plus QC's measured ratios ride in the QC report.
            "audio_relative": main.PIPELINE_STATE.get("audio_relative"),
            "audio_measured": {
                key: (qc_report.get("audio") or {}).get(key)
                for key in (
                    "vo_level_db", "music_bed_level_db", "music_ratio_db",
                    "sfx_accent_level_db", "sfx_ratio_db",
                )
            },
            "sfx_events": len(sfx_events),
            "sfx_event_kinds": sorted(
                {str(event.get("kind")) for event in sfx_events
                 if isinstance(event, dict)}
            ),
            "grade": {
                "applied": bool(main.PIPELINE_STATE.get("grade_applied")),
                "look": main.PIPELINE_STATE.get("grade_look"),
            },
            "stills": stills,
            "merged_groups": merges,
            "hook_swap": hook_swap,
            # MM33 Bagian A.6: the veto log and the REAL count of
            # context checks are mandatory report content — a produce
            # run whose count is 0 has a dead checker, and that is a
            # finding, not a detail.
            "context_veto": {
                "checks_performed": context_state.get("checks_performed", 0),
                "veto_log": context_state.get("veto_log") or [],
                "unchecked": context_state.get("unchecked") or [],
                "promotions": context_state.get("promotions") or [],
                "cleared_groups": context_state.get("cleared") or [],
            },
            "cutaways": cutaways,
            "graphics": graphics_state,
            "hook": {
                "style": "kinetic" if voice_info.get("hook_events")
                else "static",
                "events": int(voice_info.get("hook_events") or 0),
            },
            "fact_pops": {
                "count": len(plan.get("fact_pops") or []),
                "texts": [
                    pop.get("text") for pop in plan.get("fact_pops") or []
                ],
            },
            "overlays": overlays,
            "qc_status": qc_report["status"],
            "quality_status": qc_report["quality_status"],
            "mm20_gates": gates["summary"],
            "video": "documentary.mp4",
        }
        Path("produce_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(
            f"MM20 produce complete: {report['duration']}s, "
            f"{report['groups']} group(s), moving-footage share "
            f"{gates['summary']['moving_footage_ratio']:.0%}, "
            f"quality {report['quality_status']}."
        )
        return report
    finally:
        os.chdir(previous_cwd)


def main_cli(argv=None):
    parser = argparse.ArgumentParser(description="MM20 Fase B — produce phase")
    parser.add_argument("--script", required=True,
                        help="Path to the final clean script text file.")
    parser.add_argument("--package",
                        help="draft_package.json from Fase A (sources/visual plan).")
    parser.add_argument("--voiceover",
                        help="Operator VO recording; without it TTS is generated.")
    parser.add_argument("--title")
    parser.add_argument("--mood")
    parser.add_argument("--out", default="output/produce")
    args = parser.parse_args(argv)
    script = Path(args.script).read_text(encoding="utf-8")
    package = (
        json.loads(Path(args.package).read_text(encoding="utf-8"))
        if args.package else None
    )
    run_produce_phase(
        script, args.out, package=package, user_audio=args.voiceover,
        title=args.title, mood=args.mood,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
