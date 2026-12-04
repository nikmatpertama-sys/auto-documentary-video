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
  question (overlay text + VO), not a text card.
- MM27: the MM25 3-panel stack for landscape groups was removed on
  the user's verdict (the stacked film felt like a downgrade). Every
  group uses the normal full-frame smart-crop edit again.
- Subtitles are 1-2 lines, synced to the VO, and live in the vertical
  safe zone: nothing sits in the bottom 30% of the frame or under the
  right-hand FB/YT action rail. The geometry is computed in this module
  and enforced by the MM20 QC gates below.
- Micro-chapter titles overlay the footage in the same safe zone; the
  film never stops for a title card. The operator may supply them
  (chapters.json); when they do not, MM25 derives them from the script
  structure (group boundaries after the hook sentence).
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
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

import editor
import footage_queries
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

CHAPTER_FONT_SIZE = 54
CHAPTER_LABEL_FONT_SIZE = 30
CHAPTER_MARGIN_L = 56
# MM26: the chapter band sits ABOVE the caption band. At the MM25 value
# (1152) the chapter box (1152-1326) overlapped the caption box
# (1154-1300) almost completely, and the MM25 film shows chapter titles
# and subtitles garbling each other; at 950 the chapter block ends at
# y=1124, clear of the captions' 1154.
CHAPTER_MARGIN_V = 950
CHAPTER_WRAP_CHARS = 22
CHAPTER_SECONDS = 3.2
# MM25: micro-chapters are derived from the script structure when the
# operator supplies none (ATM: a long narration is carried by chapters).
# Very short scripts stay chapterless — a 4-sentence film has no room
# for chapter furniture.
AUTO_CHAPTER_MIN_SENTENCES = 6
AUTO_CHAPTER_TARGET_SENTENCES = 4

SOURCES_FONT_SIZE = 44
# MM26: the sources plate moves up to y=300 so its worst-case box
# (300-905) clears both the chapter band (950-1124) and the caption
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
    chapter_width = CHAPTER_MARGIN_L + int(
        CHAPTER_WRAP_CHARS * CHAPTER_FONT_SIZE * 0.62
    )
    chapter_box = (
        CHAPTER_MARGIN_L,
        CHAPTER_MARGIN_V,
        min(chapter_width, CANVAS_W),
        # MM25 two-part chapter overlay: the thin label line plus the
        # bold title wrapped onto at most two lines.
        CHAPTER_MARGIN_V
        + _line_height(CHAPTER_LABEL_FONT_SIZE)
        + 2 * _line_height(CHAPTER_FONT_SIZE),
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
    return {"captions": caption_box, "chapter": chapter_box, "sources": sources_box}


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


def build_plan(script, package=None, title=None, mood=None, chapters=None):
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
    resolved_chapters = list(chapters or [])
    chapters_source = "operator" if resolved_chapters else "none"
    if not resolved_chapters:
        # MM25: no operator chapters -> derive micro-chapters from the
        # script structure so the chapter-overlay grammar still applies.
        resolved_chapters = derive_chapters(scenes, sentences)
        if resolved_chapters:
            chapters_source = "auto"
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
        "chapters": resolved_chapters,
        "mm20": {
            "phase": "produce",
            "sentence_count": len(sentences),
            "sources": sources,
            "fact_check": (package or {}).get("fact_check"),
            "chapters_source": chapters_source,
        },
    }
    return plan


def load_chapters(raw):
    """Normalise operator-supplied chapter data.

    Accepts a list of {"sentence": n, "title": "..."} (or a {"chapters": [...]}
    wrapper). Chapters point at sentences, not groups, so footage-stage
    group merges can never invalidate them.
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = raw.get("chapters") or []
    chapters = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            sentence = int(item.get("sentence") or item.get("at_sentence") or 0)
        except (TypeError, ValueError):
            sentence = 0
        title = str(item.get("title") or "").strip()
        if sentence >= 1 and title:
            chapters.append({"sentence": sentence, "title": title})
    chapters.sort(key=lambda item: item["sentence"])
    return chapters


_CHAPTER_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "at",
    "is", "are", "was", "were", "it", "its", "that", "this", "these",
    "those", "with", "from", "by", "as", "can", "could", "would", "has",
    "have", "had", "not", "no", "so", "if", "when", "than", "then",
    "into", "over", "under", "about", "after", "before", "their", "they",
    "them", "we", "you", "he", "she", "his", "her", "our", "your",
}


def _titlecase(text):
    """Capitalise each word's first letter without mangling apostrophes."""
    return " ".join(
        word[:1].upper() + word[1:] for word in str(text).split() if word
    )


_CHAPTER_PRODUCTION_WORDS = {
    # MM26: staging/production vocabulary. MM25 derived titles from the
    # raw visual-plan text, so the shipped film's chapters read like
    # edit notes ("News-style Underwater Giant", "Split-screen Nomura's
    # Jellyfish"); these words can never carry a title.
    "news-style", "split-screen", "footage", "clip", "clips", "shot",
    "shots", "overlay", "lower-third", "graphic", "graphics", "icon",
    "caption", "captions", "diagram", "animation", "animated", "marker",
    "screen", "frame", "frames", "camera", "macro", "aerial", "drone",
    "overhead", "view", "angle", "low-angle", "high-angle", "image",
    "photo", "photograph", "still", "illustration", "slow-motion",
    "video", "anatomy", "wide",
}


def _chapter_content_words(text):
    lowered = str(text).lower().replace("’", "'")
    return [
        word
        for word in re.findall(r"[a-z][a-z'-]{2,}", lowered)
        if word not in _CHAPTER_STOPWORDS
        and word not in _CHAPTER_PRODUCTION_WORDS
    ]


def _chapter_title(scene, sentences, start_sentence, end_sentence):
    """Short chapter title from the chapter's own NARRATION (MM26).

    MM25 took the title from the visual plan's raw text, which is stage
    direction; the title now comes from the narration's content words —
    the chapter's opening sentence first (in spoken order), then the
    chapter's most frequent content words. Returns "" when the chapter
    has too little real content to title: the overlay then shows the
    label alone, which beats a production-note title. The ``scene``
    argument is kept for signature compatibility and no longer read.
    """
    opening = ""
    if 0 < start_sentence <= len(sentences):
        opening = sentences[start_sentence - 1]
    opening_words = _chapter_content_words(opening)
    if len(opening_words) >= 2:
        return _titlecase(" ".join(opening_words[:3]))
    counts = {}
    order = []
    for sentence in sentences[start_sentence - 1:end_sentence]:
        for word in _chapter_content_words(sentence):
            if word not in counts:
                order.append(word)
            counts[word] = counts.get(word, 0) + 1
    ranked = sorted(order, key=lambda word: (-counts[word], order.index(word)))
    if len(ranked) >= 2:
        return _titlecase(" ".join(ranked[:2]))
    return ""


def derive_chapters(scenes, sentences):
    """Auto micro-chapters from the script structure (MM25, ATM rule 6).

    Chapters start on group boundaries after the hook sentence and are
    spaced evenly over the script, 3-5 of them for a chapterable script.
    Returns [] for scripts too short to chapter.
    """
    total = len(sentences)
    if total < AUTO_CHAPTER_MIN_SENTENCES or len(scenes) < 2:
        return []
    starts = []
    scene_by_start = {}
    for scene in scenes:
        numbers = scene.get("mm20_sentence_numbers") or []
        # MM26: a chapter never opens on the closing CTA either — its
        # two sentences ("What would you like to discover next? / Let
        # us know in the comments!") are not a chapter, and titling one
        # produced the MM25 film's "Calm Ocean Surface" non-chapter.
        if numbers and 2 <= numbers[0] <= total - 2:
            starts.append(numbers[0])
            scene_by_start[numbers[0]] = scene
    if len(starts) < 2:
        return []
    target = max(3, min(5, round(total / AUTO_CHAPTER_TARGET_SENTENCES)))
    if len(starts) <= target:
        chosen = list(starts)
    else:
        chosen = []
        for index in range(target):
            pick = starts[round(index * (len(starts) - 1) / (target - 1))]
            if pick not in chosen:
                chosen.append(pick)
    chapters = []
    for index, start in enumerate(chosen):
        end = chosen[index + 1] - 1 if index + 1 < len(chosen) else total
        chapters.append({
            "sentence": start,
            "title": _chapter_title(
                scene_by_start.get(start), sentences, start, end
            ),
        })
    return chapters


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
    chapter_line = (
        f"Style: Chapter,{reference_style.DISPLAY_FONT_FAMILY},"
        f"{CHAPTER_FONT_SIZE},&H00FFFFFF,&H000000FF,&H00000000,&H64000000,"
        f"-1,0,0,0,100,100,1,0,1,3,1,7,"
        f"{CHAPTER_MARGIN_L},300,{CHAPTER_MARGIN_V},1"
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
        chapter_line,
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


# The render stage shows the hook overlay — the opening question over
# the best footage — at a fixed window (reference_style.format_hook_event
# defaults, used by append_hook_caption). MM26: sentence 1's caption is
# held while the hook shows the same words, instead of duplicating them.
HOOK_OVERLAY_START = 0.5
HOOK_OVERLAY_END = 5.4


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
        for group in caption_chunks_for_sentence(sentence_words):
            start = group[0]["offset"]
            end = max(group[-1]["offset"] + group[-1]["duration"], start + 0.70)
            if sentence_index == 0:
                # MM26: the hook overlay already shows sentence 1 during
                # [0.5, 5.4]; a caption group fully inside that window is
                # dropped, a straddling group starts when the hook fades.
                if end <= HOOK_OVERLAY_END:
                    continue
                start = max(start, HOOK_OVERLAY_END)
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


def chapter_overlay_events(plan, sentence_events, total_duration=None):
    """ASS dialogue lines for the micro-chapter titles (safe-zone overlay).

    MM25 applies the reference's two-part chapter grammar (ATM rule 5):
    a thin, letter-spaced label ("CHAPTER 1", Oswald regular, soft alpha)
    over a bold Oswald title, fading in and out while the footage keeps
    playing underneath — never a title card.

    MM26: when the film's total duration is known, a chapter whose
    window would run into the closing sources plate is shortened to
    end where the plate begins (or dropped when less than a second
    would remain) — the MM25 film's final chapter and the sources
    plate shared the closing seconds. A chapter with an empty title
    renders as the label alone rather than inventing a title.
    """
    import textwrap

    display = reference_style.DISPLAY_FONT_FAMILY
    fade = int(CHAPTER_SECONDS * 0.18 * 1000)
    events = []
    for number, chapter in enumerate(plan.get("chapters") or [], 1):
        index = int(chapter["sentence"]) - 1
        if index < 0 or index >= len(sentence_events):
            continue
        start = float(sentence_events[index]["start"])
        end = start + CHAPTER_SECONDS
        if total_duration:
            sources_start = float(total_duration) - SOURCES_SECONDS
            if start < float(total_duration) and end > sources_start:
                end = sources_start
            if end - start < 1.0:
                continue
        wrapped = textwrap.wrap(
            str(chapter.get("title") or "").upper(),
            width=CHAPTER_WRAP_CHARS,
            break_long_words=False, break_on_hyphens=False,
        )[:2]
        title = r"\N".join(wrapped).replace("{", r"\{").replace("}", r"\}")
        # One \fad for the whole event (a second tag would override the
        # first): fade in and out over the same window.
        label_tag = (
            r"{\fn" + display
            + r"\fs" + str(CHAPTER_LABEL_FONT_SIZE)
            + r"\b0\alpha&H40&\fsp8\fad(" + str(fade) + r"," + str(fade) + r")}"
        )
        text = f"{label_tag}CHAPTER {number}"
        if title:
            title_tag = (
                r"{\fn" + display
                + r"\fs" + str(CHAPTER_FONT_SIZE)
                + r"\b1\alpha&H00&\fsp0}"
            )
            text += r"\N" + title_tag + title
        events.append(
            f"Dialogue: 1,{main.ass_time(start)},{main.ass_time(end)},"
            f"Chapter,,0,0,0,,{text}"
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
    """Append chapter + sources overlays to captions.ass. Returns counts."""
    path = main.OUT / "captions.ass"
    lines = path.read_text(encoding="utf-8").splitlines()
    chapters = chapter_overlay_events(plan, sentence_events, total_duration)
    lines.extend(chapters)
    sources_event = sources_overlay_event(plan, total_duration)
    if sources_event:
        lines.append(sources_event)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"chapters": len(chapters), "sources_frame": bool(sources_event)}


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
    has_sources_frame = ",Sources," in captions_text
    add(
        "mm20_sources_frame_present",
        "pass" if has_sources_frame else "warn",
        "closing sources plate is in the cut" if has_sources_frame
        else "no sources plate (no sources recorded on the plan)",
    )
    chapters = plan.get("chapters") or []
    if chapters:
        found = captions_text.count(",Chapter,")
        add(
            "mm20_chapter_overlays_present",
            "pass" if found >= len(chapters) else "warn",
            f"{found}/{len(chapters)} chapter overlays in the cut",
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
    summary = {
        "sentences": total_sentences,
        "moving_footage_sentences": moving,
        "still_sentences": still,
        "moving_footage_ratio": round(ratio, 3),
        "moving_footage_target": MOVING_FOOTAGE_TARGET,
        "sentence_verified": relevant,
        "hook_swap_sentences": swapped_sentences,
        "code_visual_groups": code_visual_scenes,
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
                      chapters=None, title=None, mood=None):
    """Run Fase B end to end inside ``out_dir``. Returns the produce report."""
    work = Path(out_dir)
    work.mkdir(parents=True, exist_ok=True)
    previous_cwd = os.getcwd()
    os.chdir(work)
    try:
        plan = build_plan(
            script, package=package, title=title, mood=mood,
            chapters=load_chapters(chapters),
        )
        Path("plan.json").write_text(
            json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        main.start_pipeline_stage("mm20_voiceover")
        sentence_events, total_duration, voice_info = build_vo_timeline(
            plan["script"], user_audio=user_audio
        )
        main.finish_pipeline_stage()

        main.start_pipeline_stage("mm20_footage_per_sentence")
        main.fetch_footage(plan)
        stills = attach_stills_for_uncovered(plan)
        merges = merge_uncovered_groups(plan)
        if any(scene.get("code_visual") for scene in plan["scenes"]):
            raise RuntimeError(
                "A code visual survived the fallback ladder; MM20 refuses "
                "to render generated filler."
            )
        main.ensure_every_scene_has_a_visual_source(plan)
        hook_swap = apply_hook_swap(plan)
        Path("plan.json").write_text(
            json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        main.finish_pipeline_stage()

        spans = main.scene_durations(plan, sentence_events, total_duration)
        overlays = append_overlay_events(plan, sentence_events, total_duration)

        track_path, track_provenance = music_for_mood(plan.get("mood"))
        if track_path:
            os.environ["MM20_MUSIC_FILE"] = str(track_path.resolve())
        # MM31: the closing sting lands on the sources card; render()
        # derives the chapter hits itself from the plan's chapters.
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

        timeline = timeline_module.build_timeline(
            plan, spans, sentence_events, total_duration,
            fps=main.FPS, width=main.W, height=main.H,
            captions_path=main.OUT / "captions.ass",
            music={"path": main.OUT / "music_bed.wav",
                   "gain_db": main.MUSIC_GAIN_DB}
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
    parser.add_argument("--chapters",
                        help="JSON file: [{sentence, title}] micro-chapters.")
    parser.add_argument("--title")
    parser.add_argument("--mood")
    parser.add_argument("--out", default="output/produce")
    args = parser.parse_args(argv)
    script = Path(args.script).read_text(encoding="utf-8")
    package = (
        json.loads(Path(args.package).read_text(encoding="utf-8"))
        if args.package else None
    )
    chapters = (
        json.loads(Path(args.chapters).read_text(encoding="utf-8"))
        if args.chapters else None
    )
    run_produce_phase(
        script, args.out, package=package, user_audio=args.voiceover,
        chapters=chapters, title=args.title, mood=args.mood,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
