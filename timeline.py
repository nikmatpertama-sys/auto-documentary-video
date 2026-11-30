"""Centralized production timeline (Tahap 4).

Every element of the documentary is described in one timeline: real footage,
code-generated visuals, the voice-over, subtitles, music, sound effects,
transitions and scene durations. The timeline is the only place where timing is
declared, so a change to one scene can be re-applied to all other elements
instead of leaving them out of step.

The module is read-mostly: the render/audio/subtitle rules already implemented in
``main.py`` and ``reference_style.py`` stay authoritative. The timeline records
what they produced and validates that everything still lines up.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

TIMELINE_VERSION = "1.0.0"
DEFAULT_TIMELINE_PATH = "timeline.json"
TOLERANCE = 0.12

TRACK_NAMES = (
    "video",
    "voiceover",
    "subtitles",
    "music",
    "sound_effects",
    "transitions",
)

_ASS_TIME = re.compile(r"^(\d+):(\d{2}):(\d{2})[.:](\d{1,3})$")


def _round(value):
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return 0.0


def ass_time_to_seconds(value):
    match = _ASS_TIME.match(str(value or "").strip())
    if not match:
        return None
    hours, minutes, seconds, fraction = match.groups()
    # ASS writes centiseconds; ".50" means half a second, not 50 ms.
    fraction = (fraction + "000")[:3]
    return _round(
        int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(fraction) / 1000.0
    )


def parse_caption_events(captions_path):
    """Read the ASS dialogue events that will be burned into the video."""
    path = Path(captions_path)
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.startswith("Dialogue:"):
            continue
        parts = line.split(",", 9)
        if len(parts) < 10:
            continue
        start = ass_time_to_seconds(parts[1])
        end = ass_time_to_seconds(parts[2])
        if start is None or end is None:
            continue
        text = re.sub(r"\{[^}]*\}", "", parts[9]).strip()
        events.append({
            "start": start,
            "end": end,
            "duration": _round(max(0.0, end - start)),
            "text": text,
            "style": parts[3],
        })
    events.sort(key=lambda item: (item["start"], item["end"]))
    return events


def _scene_source(scene):
    if scene.get("code_visual"):
        return "code_visual"
    if scene.get("media_file"):
        if str(scene.get("visual_type") or "") == "reference_image":
            return "reference_image"
        return "footage"
    return "missing"


def build_timeline(
    plan,
    spans,
    sentence_events=None,
    total_duration=None,
    *,
    fps=30,
    width=1080,
    height=1920,
    captions_path=None,
    music=None,
    sfx=None,
    transition="cut",
    output_dir="output",
):
    """Describe every produced element on one timeline."""
    plan = plan or {}
    scenes = list(plan.get("scenes") or [])
    spans = list(spans or [])
    video = []
    for index, scene in enumerate(scenes):
        if index < len(spans):
            start, end, duration = spans[index]
        else:
            start = end = duration = 0.0
        source_type = _scene_source(scene)
        documentation = scene.get("code_visual_documentation") or {}
        video.append({
            "track": "video",
            "scene": index + 1,
            "scene_id": scene.get("scene_id"),
            "start": _round(start),
            "end": _round(end),
            "duration": _round(duration),
            "source_type": source_type,
            "path": scene.get("media_file") if source_type in ("footage", "reference_image") else (
                documentation.get("output_path") if source_type == "code_visual" else None
            ),
            "visual_type": scene.get("visual_type") or ("footage" if source_type == "footage" else None),
            "code_visual_type": (scene.get("code_visual") or {}).get("visual_type"),
            "illustrative": bool(documentation.get("illustrative")) if documentation else False,
            "disclosure": documentation.get("disclosure"),
            "component_version": documentation.get("component_version"),
            "transition_in": transition if index else "none",
            "transition_out": transition if index < len(scenes) - 1 else "none",
        })

    resolved_total = total_duration
    if resolved_total in (None, ""):
        resolved_total = spans[-1][1] if spans else 0.0
    resolved_total = _round(resolved_total)

    voiceover = []
    for index, event in enumerate(sentence_events or []):
        if not isinstance(event, dict):
            continue
        voiceover.append({
            "track": "voiceover",
            "sentence": index + 1,
            "start": _round(event.get("start")),
            "end": _round(event.get("end")),
            "duration": _round(float(event.get("end", 0)) - float(event.get("start", 0))),
            "text": str(event.get("text") or "")[:400],
        })

    subtitles = []
    for index, event in enumerate(parse_caption_events(captions_path) if captions_path else []):
        event = dict(event)
        event["track"] = "subtitles"
        event["caption"] = index + 1
        subtitles.append(event)

    transitions = [
        {
            "track": "transitions",
            "after_scene": item["scene"],
            "at": item["end"],
            "type": transition,
        }
        for item in video[:-1]
    ]

    music_track = None
    if music:
        path = music.get("path") if isinstance(music, dict) else music
        music_track = {
            "track": "music",
            "path": str(path) if path else None,
            "start": _round((music or {}).get("start", 0.0)) if isinstance(music, dict) else 0.0,
            "end": _round((music or {}).get("end", resolved_total)) if isinstance(music, dict) else resolved_total,
            "gain_db": (music or {}).get("gain_db") if isinstance(music, dict) else None,
            "ducked_under_voiceover": True,
        }

    sfx_events = []
    if sfx:
        if isinstance(sfx, dict):
            events = sfx.get("events") or []
            path = sfx.get("path")
        else:
            events, path = [], sfx
        for event in events:
            if not isinstance(event, dict):
                continue
            sfx_events.append({
                "track": "sound_effects",
                "kind": str(event.get("kind") or "effect"),
                "at": _round(event.get("at")),
                "path": str(path) if path else None,
            })

    timeline = {
        "version": TIMELINE_VERSION,
        "title": str(plan.get("title") or ""),
        "topic": str(plan.get("topic") or ""),
        "duration": resolved_total,
        "fps": int(fps),
        "width": int(width),
        "height": int(height),
        "output_dir": str(output_dir),
        "tracks": {
            "video": {"name": "video", "items": video},
            "voiceover": {"name": "voiceover", "items": voiceover},
            "subtitles": {"name": "subtitles", "items": subtitles},
            "music": {"name": "music", "item": music_track},
            "sound_effects": {"name": "sound_effects", "items": sfx_events},
            "transitions": {"name": "transitions", "items": transitions},
        },
        "scenes": [
            {
                "scene": item["scene"],
                "start": item["start"],
                "end": item["end"],
                "duration": item["duration"],
                "source_type": item["source_type"],
                "path": item["path"],
                "visual_type": item["visual_type"],
            }
            for item in video
        ],
    }
    return timeline


def scene_items(timeline):
    return list(((timeline or {}).get("tracks") or {}).get("video", {}).get("items") or [])


def track_items(timeline, track):
    entry = ((timeline or {}).get("tracks") or {}).get(track) or {}
    return list(entry.get("items") or [])


def validate_timeline(timeline, *, tolerance=TOLERANCE):
    """Return human-readable problems; an empty list means the timeline is sound."""
    problems = []
    if not isinstance(timeline, dict):
        return ["timeline is not an object"]
    items = scene_items(timeline)
    if not items:
        problems.append("no video scenes on the timeline")
    total = _round((timeline or {}).get("duration"))
    cursor = 0.0
    for position, item in enumerate(items, 1):
        if item.get("scene") != position:
            problems.append("scene {} is out of order".format(position))
        if item.get("duration") is None or float(item.get("duration") or 0) <= 0:
            problems.append("scene {} has no duration".format(position))
        if abs(float(item.get("start") or 0) - cursor) > tolerance:
            problems.append(
                "scene {} starts at {:.2f}s but the previous scene ends at {:.2f}s".format(
                    position, float(item.get("start") or 0), cursor
                )
            )
        if float(item.get("end") or 0) + tolerance < float(item.get("start") or 0):
            problems.append("scene {} ends before it starts".format(position))
        if item.get("source_type") == "missing":
            problems.append("scene {} has neither footage nor a code visual".format(position))
        if item.get("source_type") == "code_visual" and not item.get("code_visual_type"):
            problems.append("scene {} code visual has no component type".format(position))
        cursor = float(item.get("end") or 0)
    if items and total and abs(cursor - total) > max(tolerance, 0.5):
        problems.append(
            "the last scene ends at {:.2f}s but the timeline is {:.2f}s".format(cursor, total)
        )
    for event in track_items(timeline, "voiceover"):
        if float(event.get("end") or 0) > total + max(1.0, tolerance):
            problems.append(
                "voice-over sentence {} runs past the timeline".format(event.get("sentence"))
            )
            break
    for event in track_items(timeline, "subtitles"):
        if float(event.get("end") or 0) > total + max(1.5, tolerance):
            problems.append("a subtitle event runs past the timeline")
            break
    music = (((timeline or {}).get("tracks") or {}).get("music") or {}).get("item")
    if music and float(music.get("end") or 0) + 1.0 < total:
        problems.append("the music bed ends before the video")
    return problems


def retime_scene(timeline, scene_number, new_duration, *, tolerance=TOLERANCE):
    """Change one scene's duration and move every later element with it."""
    items = scene_items(timeline)
    index = int(scene_number) - 1
    if index < 0 or index >= len(items):
        raise KeyError("unknown scene {}".format(scene_number))
    new_duration = max(0.1, _round(new_duration))
    old_duration = float(items[index]["duration"])
    delta = _round(new_duration - old_duration)
    old_end = float(items[index]["end"])
    items[index]["duration"] = new_duration
    items[index]["end"] = _round(float(items[index]["start"]) + new_duration)
    for later in items[index + 1:]:
        later["start"] = _round(float(later["start"]) + delta)
        later["end"] = _round(float(later["end"]) + delta)
    for track in ("voiceover", "subtitles"):
        for event in track_items(timeline, track):
            if float(event.get("start") or 0) >= old_end - tolerance:
                event["start"] = _round(float(event["start"]) + delta)
                event["end"] = _round(float(event["end"]) + delta)
    for event in track_items(timeline, "sound_effects"):
        if float(event.get("at") or 0) >= old_end - tolerance:
            event["at"] = _round(float(event["at"]) + delta)
    for event in track_items(timeline, "transitions"):
        if float(event.get("at") or 0) >= old_end - tolerance:
            event["at"] = _round(float(event["at"]) + delta)
    music = (((timeline or {}).get("tracks") or {}).get("music") or {}).get("item")
    if music:
        music["end"] = _round(float(music.get("end") or 0) + delta)
    timeline["duration"] = _round(float(timeline.get("duration") or 0) + delta)
    scenes = (timeline or {}).get("scenes") or []
    if index < len(scenes):
        scenes[index]["duration"] = new_duration
        scenes[index]["end"] = items[index]["end"]
        for later in scenes[index + 1:]:
            later["start"] = _round(float(later["start"]) + delta)
            later["end"] = _round(float(later["end"]) + delta)
    return timeline


def resync(timeline):
    """Rebuild the flat scene list from the video track."""
    timeline["scenes"] = [
        {
            "scene": item["scene"],
            "start": item["start"],
            "end": item["end"],
            "duration": item["duration"],
            "source_type": item["source_type"],
            "path": item["path"],
            "visual_type": item["visual_type"],
        }
        for item in scene_items(timeline)
    ]
    if scene_items(timeline):
        timeline["duration"] = _round(scene_items(timeline)[-1]["end"])
    return timeline


def timeline_summary(timeline):
    items = scene_items(timeline)
    code_visuals = [item for item in items if item.get("source_type") == "code_visual"]
    footage = [item for item in items if item.get("source_type") == "footage"]
    reference_images = [
        item for item in items if item.get("source_type") == "reference_image"
    ]
    return {
        "duration": _round((timeline or {}).get("duration")),
        "fps": (timeline or {}).get("fps"),
        "resolution": "{}x{}".format((timeline or {}).get("width"), (timeline or {}).get("height")),
        "scenes": len(items),
        "footage_scenes": len(footage),
        "code_visual_scenes": len(code_visuals),
        "voiceover_sentences": len(track_items(timeline, "voiceover")),
        "subtitle_events": len(track_items(timeline, "subtitles")),
        "sound_effects": len(track_items(timeline, "sound_effects")),
        "has_music": bool((((timeline or {}).get("tracks") or {}).get("music") or {}).get("item")),
        "problems": validate_timeline(timeline),
    }


def _atomic_write(path, payload):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(destination.parent),
        prefix="." + destination.name + ".", suffix=".tmp", delete=False,
    )
    try:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.flush()
        import os

        os.fsync(handle.fileno())
        handle.close()
        os.replace(handle.name, destination)
    finally:
        if not handle.closed:
            handle.close()
        if Path(handle.name).exists():
            try:
                Path(handle.name).unlink()
            except OSError:
                pass
    return destination


def save_timeline(timeline, path=DEFAULT_TIMELINE_PATH):
    return _atomic_write(path, timeline)


def load_timeline(path=DEFAULT_TIMELINE_PATH):
    source = Path(path)
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("timeline must be a JSON object")
    return payload


def write_timeline(*args, **kwargs):
    if args and isinstance(args[0], dict):
        return save_timeline(args[0], *(args[1:]), **kwargs)
    if args and not isinstance(args[0], dict):
        return save_timeline(args[1], args[0], **kwargs)
    return save_timeline(kwargs.get("timeline"), kwargs.get("path", DEFAULT_TIMELINE_PATH))


def build_production_timeline(*args, **kwargs):
    return build_timeline(*args, **kwargs)


def create_timeline(*args, **kwargs):
    return build_timeline(*args, **kwargs)


__all__ = [
    "TIMELINE_VERSION",
    "TRACK_NAMES",
    "ass_time_to_seconds",
    "build_timeline",
    "load_timeline",
    "parse_caption_events",
    "resync",
    "retime_scene",
    "save_timeline",
    "scene_items",
    "timeline_summary",
    "track_items",
    "validate_timeline",
    "write_timeline",
]
