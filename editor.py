"""Cinematic edit engine: shot planning, camera moves and transitions.

The renderer used to play exactly one clip for a whole scene and then join the
scene files with ``-c copy``. That is why the delivered film looked like raw
footage with narration on top: a single static shot for six or eight seconds,
hard cuts between clips whose aspect ratios did not match, and a clip that
restarted from its first frame whenever it was reused or too short.

This module turns the same approved footage into an edit:

* a scene is cut into several shots whose source ranges never overlap - in
  the scene, or anywhere else in the film - so the viewer never sees the
  same frames twice;
* shots are placed only inside the clip's black-free segments, alternate
  between distant parts of the clip (or a verified cutaway clip), follow a
  real wide-to-detail shot-size ladder, and snap to sentence boundaries;
* a clip shorter than its shot is slowed down (a natural speed ramp) instead of
  being looped from black frame one - but never below half speed: a clip
  that cannot cover its scene is rejected, not stretched across it;
* every shot has a camera move (push in, pull out, pan, drift) and alternating
  shot sizes on one 1080x1920 canvas;
* landscape footage always fills the vertical frame: a verified subject-aware
  crop when one exists, otherwise a deterministic cover crop - and when the
  subject is genuinely wider than 9:16 the whole frame floats on a soft blurred
  fill of itself. No black bars, never two aspect treatments in one film;
* in-scene cuts stay hard cuts, scene changes cross-fade, and a single grade is
  applied to the whole film, so the result reads as one edited piece.

The module is deliberately independent of ``main.py``: the caller injects a
``probe`` function and a ``run_command`` function, which keeps the edit engine
testable without the production pipeline.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

EDIT_VERSION = "mm17"

# A scene change is a short cross-fade; shots inside a scene stay hard cuts.
DEFAULT_TRANSITION_SECONDS = 0.30
DEFAULT_SHOT_SECONDS = 2.4
DEFAULT_MAX_SHOTS = 5
MIN_SHOT_SECONDS = 1.2
MAX_SHOTS = 6

# MM19: a single still held longer than this is one frozen shot for the
# whole stretch (run #171 scene 6: one still, one 28.9s push_in, and the
# film's worst duplicate cluster). Past it the still is cut into several
# Ken Burns shots at sentence boundaries, like footage.
LONG_STILL_SECONDS = 10.0

# Motion vocabulary, cycled deterministically so neighbouring shots differ.
MOTIONS = ("push_in", "pan_right", "pull_out", "pan_left", "drift")

# Real shot-size ladder (MM17): the old alternation was 1.00 vs 1.06, a 6%
# difference nobody can see. These steps read as wide -> medium -> detail.
SHOT_SIZE_LADDER = (1.00, 1.22, 1.10, 1.35)

# Two shots of one clip never start within this many seconds of each other,
# and - the stronger guarantee - their source ranges never overlap at all.
MIN_IN_POINT_GAP_SECONDS = 1.5

# A shot may be slowed to half speed at most. Below that a short clip is not
# "slowed down", it is stretched across a scene it cannot cover (run #168
# played a 7.66 s clip for 35.6 s of screen time); such a clip is rejected
# for the scene instead of being smeared over it.
MIN_SHOT_SPEED = 0.5

# In-scene cut points snap to the nearest sentence boundary within this
# tolerance, so the picture changes when the narration changes subject.
SENTENCE_SNAP_TOLERANCE_SECONDS = 0.6


class ClipUnusableError(RuntimeError):
    """A scene's clip cannot cover the scene with non-overlapping shots."""

# One look for the whole film: slightly richer contrast/saturation and a gentle
# sharpen after the 9:16 conversion.
#
# MM18: the eq contrast pivots at mid-grey, so it pushes shadows DOWN (a
# borderline-dark frame at luma 41 leaves the grade at 36). The per-segment
# black checks run on ungraded segments, but the picture master is graded -
# run #169's scene 2 opened just above blackdetect's threshold and the grade
# crushed its first 1.46 s under it, so the black was born at assembly, not
# in any segment or in the cross-fade. The lutyuv floor keeps graded shadows
# above the blackdetect floor (pix_th 0.10 measures black at luma ~38), so
# the grade can never manufacture a black stretch out of dark-but-visible
# footage.
GRADE_FILTER = (
    "eq=contrast=1.05:saturation=1.06:gamma=0.99,"
    "unsharp=5:5:0.35:5:5:0.0,"
    "lutyuv=y='max(val,44)',"
    # MM25: a gentle vignette is the cinematic finish named in the
    # installed ultimate-video-editing compositing recipes. It runs after
    # the MM18 luma floor and darkens only the frame edges spatially, so
    # it cannot manufacture a black stretch the way the old grade did.
    "vignette=angle=PI/5"
)

COVER_MODE = "cover"
FIT_MODE = "fit"

# MM25 panel layout: a landscape scene may be composed as a vertical
# stack of three DIFFERENT clips (the installed ultimate-video-editing
# compositing recipes' split-screen stack, adapted to the 9:16 canvas).
# Three panels of 1080x640 fill 1080x1920 exactly — no black bars, no
# forced vertical crop of a landscape frame.
PANEL_COUNT = 3


def panel_geometry(width=1080, height=1920, count=PANEL_COUNT):
    """Panel rectangles ``(x, y, w, h)`` for the vertical stack.

    The panels tile the canvas exactly: same width as the canvas, equal
    heights, no gaps and no overlap.
    """
    count = max(1, int(count))
    panel_height = int(height) // count
    return [
        (0, index * panel_height, int(width), panel_height)
        for index in range(count)
    ]


def _valid_panel_spec(spec):
    """True when a scene's MM25 panel spec can actually be rendered."""
    if not isinstance(spec, dict):
        return False
    clips = spec.get("clips") or []
    if len(clips) != PANEL_COUNT:
        return False
    sources = [str(clip.get("source") or "") for clip in clips]
    if any(not source for source in sources):
        return False
    if len(set(sources)) != PANEL_COUNT:
        return False
    return bool(spec.get("windows"))


# ------------------------------------------------------------------
# planning
# ------------------------------------------------------------------


def _frames(seconds, fps):
    return max(1, int(round(float(seconds) * float(fps))))


def _split_frames(total_frames, count):
    """Split a frame budget into ``count`` as-equal-as-possible shot lengths."""
    count = max(1, int(count))
    base, extra = divmod(int(total_frames), count)
    return [base + (1 if index < extra else 0) for index in range(count)]


def shot_count(duration, shot_seconds=DEFAULT_SHOT_SECONDS, max_shots=DEFAULT_MAX_SHOTS):
    """How many shots a scene needs to feel edited without chopping it up.

    A fast cut every 2-3 seconds is the rhythm of the reference format. Very
    short scenes stay one shot: splitting a two second scene into three pieces
    reads as a stutter, not as editing.
    """
    duration = max(0.0, float(duration))
    if duration <= 1.6 or shot_seconds <= 0:
        return 1
    count = int(round(duration / float(shot_seconds)))
    count = max(1, min(int(max_shots), MAX_SHOTS, count))
    while count > 1 and duration / count < MIN_SHOT_SECONDS:
        count -= 1
    return count


def scene_visual_kind(scene):
    """What kind of picture a scene uses: footage, still or generated visual."""
    if scene.get("code_visual"):
        return "code_visual"
    if scene.get("visual_type") == "reference_image":
        return "reference_image"
    return "footage"


def _crop_bias(scene):
    """Horizontal subject bias (0..1) from the verified crop plan, else centre."""
    return _crop_bias_at(scene, 0.0)


def _crop_bias_at(scene, in_point):
    """Subject bias for one shot: the reframe point nearest its in-point.

    Averaging every tracked point over the scene (the old behaviour) centres
    the crop on a subject position the shot may never show; the point whose
    timestamp is closest to the shot's own in-point is the framing the
    verifier actually approved for that moment of the clip.
    """
    plan = scene.get("smart_vertical_reframe")
    if not isinstance(plan, dict):
        return 0.5
    points = plan.get("points")
    if not isinstance(points, list) or not points:
        return 0.5
    timed = []
    plain = []
    for point in points:
        try:
            value = float(point.get("x"))
        except (TypeError, ValueError, AttributeError):
            continue
        plain.append(value)
        try:
            timed.append((abs(float(point.get("t")) - float(in_point)), value))
        except (TypeError, ValueError, AttributeError):
            continue
    if timed:
        timed.sort(key=lambda item: item[0])
        return min(0.98, max(0.02, timed[0][1]))
    if not plain:
        return 0.5
    return min(0.98, max(0.02, sum(plain) / len(plain)))


def _fill_mode(scene, info):
    """How the source fills the vertical frame."""
    if scene_visual_kind(scene) == "reference_image":
        # MM26: a LANDSCAPE still fills the frame with the full-bleed
        # cover crop (its Ken Burns move plays inside the crop) instead
        # of floating on blurred bars — the MM25 film's sea-anemone
        # still sat letterboxed for 7.6s. Portrait/square stills keep
        # the fit treatment, and unknown dimensions stay conservative.
        try:
            still_w = int(info.get("width") or 0)
            still_h = int(info.get("height") or 0)
        except (TypeError, ValueError):
            still_w = still_h = 0
        if still_w > still_h > 0:
            return COVER_MODE
        return FIT_MODE
    plan = scene.get("smart_vertical_reframe")
    if isinstance(plan, dict) and plan.get("mode") == "whole_frame_fit_9x16":
        return FIT_MODE
    try:
        width = int(info.get("width") or 0)
        height = int(info.get("height") or 0)
    except (TypeError, ValueError):
        width = height = 0
    if width and height and width > height:
        # Landscape without a verified crop: cover the frame deterministically.
        return COVER_MODE
    return COVER_MODE


def _window_for(info, duration):
    """Usable picture window inside a clip, as ``(start, end)``."""
    window = info.get("window")
    if isinstance(window, (list, tuple)) and len(window) == 2:
        try:
            start, end = float(window[0]), float(window[1])
            if end - start >= 0.25:
                return max(0.0, start), end
        except (TypeError, ValueError):
            pass
    total = float(info.get("duration") or 0.0)
    return 0.0, max(0.0, total)


def _segments_for(info, duration):
    """Black-free segments of a clip, as sorted ``(start, end)`` pairs.

    The probe supplies ``segments`` when it measured the clip's black spans
    (a clip can be bright at both edges and black in the middle - run #168,
    scene 5). Without them the edge-trimmed window is the only segment.
    """
    raw = info.get("segments")
    cleaned = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            try:
                start, end = float(item[0]), float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if end - start >= 0.25:
                cleaned.append((max(0.0, start), end))
    if cleaned:
        return sorted(cleaned)
    start, end = _window_for(info, duration)
    if end - start >= 0.25:
        return [(start, end)]
    return []


def _free_intervals(segments, used_ranges):
    """Segment pieces not already consumed by earlier shots of this source."""
    intervals = []
    for start, end in segments:
        pieces = [(start, end)]
        for used_start, used_end in sorted(used_ranges):
            remaining = []
            for piece_start, piece_end in pieces:
                if used_end <= piece_start or used_start >= piece_end:
                    remaining.append((piece_start, piece_end))
                    continue
                if used_start > piece_start:
                    remaining.append((piece_start, used_start))
                if used_end < piece_end:
                    remaining.append((used_end, piece_end))
            pieces = remaining
        intervals.extend(pieces)
    return sorted(intervals)


def _place_source_shots(intervals, durations, prior_points, *, window_mid,
                        alternate_regions):
    """Place shots inside free intervals so their ranges never overlap.

    Returns ``(placements, speed)`` - one ``(in_point, source_seconds)`` per
    requested duration - or ``None`` when the free material cannot cover the
    shots even at ``MIN_SHOT_SPEED``. With ``alternate_regions`` the shots
    alternate between the early and late halves of the material, so two
    neighbouring shots of one clip show genuinely different parts of it
    (the single-clip form of an A/B cutaway).
    """
    total_free = sum(end - start for start, end in intervals)
    total_needed = sum(durations)
    if total_needed <= 0:
        return [], 1.0
    speed = 1.0
    if total_free < total_needed:
        speed = total_free / total_needed
        if speed < MIN_SHOT_SPEED:
            return None
    # Shots are packed from both ends of the free material: odd shots grow
    # from the start of an interval, even shots from its end. Neighbouring
    # shots therefore come from distant parts of the clip (the single-clip
    # form of an A/B cutaway) while their ranges can never overlap.
    pool = [[start, end] for start, end in intervals]
    placed_points = list(prior_points)
    placements = []
    for index, duration in enumerate(durations):
        need = duration * speed
        from_end = alternate_regions and index % 2 == 1
        fitting = [
            interval for interval in pool
            if interval[1] - interval[0] >= need - 1e-6
        ]
        if not fitting:
            return None
        chosen = fitting[-1] if from_end else fitting[0]
        in_point = chosen[1] - need if from_end else chosen[0]
        # Best effort: keep this in-point at least MIN_IN_POINT_GAP_SECONDS
        # away from every other shot of the same source, shifting along the
        # interval when it still fits the shot afterwards.
        for _ in range(8):
            conflict = [
                point for point in placed_points
                if abs(in_point - point) < MIN_IN_POINT_GAP_SECONDS
            ]
            if not conflict:
                break
            if from_end:
                shifted = min(
                    point - MIN_IN_POINT_GAP_SECONDS
                    for point in conflict if point >= in_point
                ) if any(point >= in_point for point in conflict) else in_point
                if shifted >= in_point or shifted < chosen[0] - 1e-6:
                    break
            else:
                shifted = max(
                    point + MIN_IN_POINT_GAP_SECONDS
                    for point in conflict if point <= in_point
                ) if any(point <= in_point for point in conflict) else in_point
                if shifted <= in_point or chosen[1] - shifted < need - 1e-6:
                    break
            in_point = shifted
        if from_end:
            chosen[1] = in_point
        else:
            chosen[0] = in_point + need
        placed_points.append(in_point)
        placements.append((in_point, need))
    return placements, speed


def _snap_splits(visual_frames, count, bounds, fps):
    """Frame splits whose cut points snap to nearby sentence boundaries.

    ``bounds`` are sentence-start times relative to the scene start. A cut
    that would fall mid-sentence moves to the boundary when one is within
    ``SENTENCE_SNAP_TOLERANCE_SECONDS``; shots that become too short are
    merged into their neighbour so no shot drops below MIN_SHOT_SECONDS.
    """
    splits = _split_frames(visual_frames, count)
    if count <= 1 or not bounds:
        return splits
    boundaries = []
    cursor = 0
    for length in splits[:-1]:
        cursor += length
        target = cursor / float(fps)
        best = None
        for bound in bounds:
            try:
                delta = abs(float(bound) - target)
            except (TypeError, ValueError):
                continue
            if delta <= SENTENCE_SNAP_TOLERANCE_SECONDS and (
                best is None or delta < best[0]
            ):
                best = (delta, float(bound))
        boundaries.append(
            int(round(best[1] * fps)) if best is not None else cursor
        )
    lengths = []
    previous = 0
    for boundary in boundaries:
        boundary = max(previous + 1, boundary)
        lengths.append(boundary - previous)
        previous = boundary
    lengths.append(visual_frames - previous)
    min_frames = _frames(MIN_SHOT_SECONDS, fps)
    merged = []
    for length in lengths:
        if merged and (length < min_frames or merged[-1] < min_frames):
            merged[-1] += length
        else:
            merged.append(length)
    if len(merged) > 1 and merged[-1] < min_frames:
        merged[-2] += merged[-1]
        merged.pop()
    return [max(1, length) for length in merged] or [visual_frames]


def plan_shots(
    plan,
    spans,
    *,
    probe,
    fps=30,
    width=1080,
    height=1920,
    shot_seconds=DEFAULT_SHOT_SECONDS,
    max_shots=DEFAULT_MAX_SHOTS,
    transition=DEFAULT_TRANSITION_SECONDS,
    transition_style="fade",
    sentence_bounds=None,
):
    """Turn scenes into an ordered shot list with camera moves.

    ``probe(path)`` must return ``{"duration", "width", "height", "window"}``
    and may return ``"segments"``: the clip's black-free segments. Every
    scene's visual length is extended by ``transition`` so the scene
    cross-fades without stealing time from the narration: in the assembled
    film scene *k* still starts exactly at its planned time.

    MM17 guarantees, per source clip and across the whole film:

    * shot source ranges never overlap - the viewer never watches the same
      frames twice, in this scene or a later one;
    * shots are placed only inside black-free segments;
    * a clip too short to cover its scene without dropping below
      ``MIN_SHOT_SPEED`` raises :class:`ClipUnusableError` instead of being
      stretched across the scene;
    * when a scene carries a verified second clip (``cutaway_file``), shots
      alternate between the two sources; with one clip they alternate
      between its early and late halves;
    * ``sentence_bounds`` (``{scene_index: [seconds relative to the scene
      start]}``) snaps in-scene cuts to sentence boundaries.
    """
    transition = max(0.0, float(transition))
    shot_seconds = max(0.4, float(shot_seconds))
    scenes = list((plan or {}).get("scenes") or [])
    bounds_by_scene = sentence_bounds or {}
    shots = []
    scene_rows = []
    used_ranges = {}
    used_points = {}

    for scene_index, (scene, span) in enumerate(zip(scenes, spans), 1):
        try:
            scene_start, _scene_end, scene_duration = (
                float(span[0]), float(span[1]), float(span[2])
            )
        except (TypeError, ValueError, IndexError):
            raise RuntimeError(f"Scene {scene_index} has an unusable timing span.")
        scene_duration = max(0.4, scene_duration)
        visual_seconds = scene_duration + transition
        visual_frames = _frames(visual_seconds, fps)

        kind = scene_visual_kind(scene)
        source = str(scene.get("media_file") or "")
        info = {}
        if kind in ("footage", "reference_image"):
            if not source:
                raise RuntimeError(
                    f"Scene {scene_index} has no media file for the edit engine."
                )
            info = probe(source) or {}

        # MM25: a scene carrying a valid panel spec becomes ONE panel
        # shot — three different clips stacked on the canvas, the panel
        # mapped to the spoken sentence playing while the other two hold
        # a frozen frame. Planning/feasibility happened upstream (the
        # produce phase); here the spec is only normalised onto the
        # scene's visual length (narration length + transition tail).
        panel_spec = scene.get("mm20_panels") if kind == "footage" else None
        if _valid_panel_spec(panel_spec):
            windows = []
            for window in panel_spec["windows"]:
                try:
                    w_start = max(0.0, float(window["start"]))
                    w_end = min(visual_seconds, float(window["end"]))
                    w_panel = int(window["panel"])
                except (TypeError, ValueError, KeyError):
                    continue
                if w_end - w_start >= 0.05 and 0 <= w_panel < PANEL_COUNT:
                    windows.append({
                        "start": round(w_start, 3),
                        "end": round(w_end, 3),
                        "panel": w_panel,
                    })
            windows.sort(key=lambda item: item["start"])
            if windows:
                windows[0]["start"] = 0.0
                windows[-1]["end"] = round(visual_seconds, 3)
                shot = {
                    "index": len(shots) + 1,
                    "scene": scene_index,
                    "shot_in_scene": 1,
                    "scene_start": round(scene_start, 3),
                    "start": round(scene_start, 3),
                    "duration": round(visual_seconds, 4),
                    "kind": "panel_layout",
                    "source": source,
                    "in_point": 0.0,
                    "source_end": 0.0,
                    "speed": 1.0,
                    "motion": "panel_stack",
                    "punch_in": 1.0,
                    "fill": "panel",
                    "crop_bias": 0.5,
                    "transition": (
                        transition_style if scene_index > 1 else "cut"
                    ),
                    "panels": [
                        {
                            "source": str(clip.get("source")),
                            "in_point": round(float(clip.get("in_point") or 0.0), 3),
                            "freeze_point": round(
                                float(clip.get("freeze_point") or 0.0), 3
                            ),
                            "speed": round(float(clip.get("speed") or 1.0), 4),
                            "crop_bias": round(
                                float(clip.get("crop_bias") or 0.5), 4
                            ),
                        }
                        for clip in panel_spec["clips"]
                    ],
                    "panel_windows": windows,
                }
                shots.append(shot)
                scene_rows.append({
                    "scene": scene_index,
                    "kind": kind,
                    "layout": "panels",
                    "start": round(scene_start, 3),
                    "narration_seconds": round(scene_duration, 3),
                    "visual_seconds": round(visual_frames / float(fps), 3),
                    "shots": [shot["index"]],
                    "fill": "panel",
                    "sources": [panel["source"] for panel in shot["panels"]],
                    "reused_from_scene": scene.get("reused_footage_from_scene"),
                })
                continue

        count = (
            shot_count(scene_duration, shot_seconds, max_shots)
            if kind == "footage"
            # MM19: a long still is cut into several Ken Burns shots at
            # sentence boundaries instead of one frozen push_in (run #171
            # scene 6: 28.9s, one shot). Short stills stay one shot.
            else shot_count(scene_duration, shot_seconds, max_shots)
            if kind == "reference_image" and scene_duration > LONG_STILL_SECONDS
            else 1
        )
        bounds = bounds_by_scene.get(scene_index) or bounds_by_scene.get(str(scene_index))
        frame_splits = _snap_splits(visual_frames, count, bounds, fps)
        count = len(frame_splits)
        fill = _fill_mode(scene, info)

        # Sources for this scene: the approved clip, plus its verified
        # cutaway when the footage stage stored one.
        scene_sources = []
        if kind == "footage":
            scene_sources.append({
                "source": source,
                "segments": _segments_for(info, scene_duration),
            })
            cutaway = str(scene.get("cutaway_file") or "")
            if cutaway and cutaway != source:
                try:
                    cutaway_info = probe(cutaway) or {}
                    cutaway_segments = _segments_for(cutaway_info, scene_duration)
                except Exception:
                    cutaway_segments = []
                if cutaway_segments:
                    scene_sources.append({
                        "source": cutaway,
                        "segments": cutaway_segments,
                    })

        # Assign shots to sources (alternating when a cutaway exists) and
        # place every shot inside black-free, not-yet-used material.
        placements = {}
        if kind == "footage":
            durations = [frames / float(fps) for frames in frame_splits]
            assigned = {}
            for local, duration in enumerate(durations, 1):
                owner = scene_sources[(local - 1) % len(scene_sources)]
                assigned.setdefault(owner["source"], []).append((local, duration))
            placed_all = None
            attempts = [assigned]
            if len(scene_sources) > 1:
                # If one source cannot cover its share, the other takes all.
                attempts.append({
                    scene_sources[0]["source"]: list(enumerate(durations, 1)),
                })
                attempts.append({
                    scene_sources[1]["source"]: list(enumerate(durations, 1)),
                })
            for attempt in attempts:
                candidate = {}
                failed = False
                for entry in scene_sources:
                    owned = attempt.get(entry["source"])
                    if not owned:
                        continue
                    intervals = _free_intervals(
                        entry["segments"], used_ranges.get(entry["source"], [])
                    )
                    if scene.get("reused_footage_from_scene") is not None and intervals:
                        # A clip standing in for a second scene keeps its
                        # shots in the back half of its free material, so it
                        # never replays the frames its first scene showed.
                        extent_start = min(start for start, _ in intervals)
                        extent_end = max(end for _, end in intervals)
                        back_start = extent_start + (extent_end - extent_start) * 0.5
                        back = [
                            (max(start, back_start), end)
                            for start, end in intervals
                            if end > back_start
                        ]
                        back = [(s, e) for s, e in back if e - s >= 0.25]
                        if back:
                            placed_back = _place_source_shots(
                                back,
                                [duration for _local, duration in owned],
                                used_points.get(entry["source"], []),
                                window_mid=(extent_start + extent_end) / 2.0,
                                alternate_regions=len(scene_sources) == 1,
                            )
                            if placed_back is not None:
                                candidate[entry["source"]] = (
                                    owned, placed_back)
                                continue
                    placed = _place_source_shots(
                        intervals,
                        [duration for _local, duration in owned],
                        used_points.get(entry["source"], []),
                        window_mid=(
                            (
                                min(start for start, _ in entry["segments"])
                                + max(end for _, end in entry["segments"])
                            ) / 2.0 if entry["segments"] else 0.0
                        ),
                        alternate_regions=len(scene_sources) == 1,
                    )
                    if placed is None:
                        failed = True
                        break
                    candidate[entry["source"]] = (owned, placed)
                if not failed:
                    placed_all = candidate
                    break
            if placed_all is None:
                raise ClipUnusableError(
                    f"Scene {scene_index}: clip {source!r} cannot cover "
                    f"{visual_seconds:.2f}s of screen time with "
                    "non-overlapping shots inside its black-free segments "
                    f"at speed >= {MIN_SHOT_SPEED}; the footage stage must "
                    "supply a longer or cleaner clip."
                )
            for entry in scene_sources:
                owned_placed = placed_all.get(entry["source"])
                if not owned_placed:
                    continue
                owned, (placed, speed) = owned_placed
                ranges = used_ranges.setdefault(entry["source"], [])
                points = used_points.setdefault(entry["source"], [])
                for (local, _duration), (in_point, source_seconds) in zip(owned, placed):
                    placements[local] = {
                        "source": entry["source"],
                        "in_point": in_point,
                        "source_seconds": source_seconds,
                        "speed": speed,
                    }
                    ranges.append((in_point, in_point + source_seconds))
                    points.append(in_point)

        motion_offset = (scene_index - 1) % len(MOTIONS)
        scene_shot_ids = []
        cursor = scene_start
        for local, frames in enumerate(frame_splits, 1):
            shot_duration = frames / float(fps)
            placement = placements.get(local) or {}
            shot_source = placement.get("source", source)
            in_point = float(placement.get("in_point", 0.0))
            speed = float(placement.get("speed", 1.0))
            source_seconds = float(
                placement.get("source_seconds", shot_duration * speed)
            )
            motion = MOTIONS[(motion_offset + local - 1) % len(MOTIONS)]
            if scene_index == 1 and local == 1:
                motion = "push_in"
            # A real shot-size ladder, cycled per shot inside the scene.
            punch = SHOT_SIZE_LADDER[(local - 1) % len(SHOT_SIZE_LADDER)]

            shot = {
                "index": len(shots) + 1,
                "scene": scene_index,
                "shot_in_scene": local,
                "scene_start": round(scene_start, 3),
                "start": round(cursor, 3),
                "duration": round(shot_duration, 4),
                "kind": kind,
                "source": shot_source if kind in ("footage", "reference_image") else None,
                "in_point": round(in_point, 3),
                "source_end": round(in_point + source_seconds, 3),
                "speed": round(speed, 4),
                "motion": motion,
                "punch_in": punch,
                "fill": fill,
                "crop_bias": round(_crop_bias_at(scene, in_point), 4),
                "transition": transition_style if local == 1 and scene_index > 1 else "cut",
            }
            shots.append(shot)
            scene_shot_ids.append(shot["index"])
            cursor += shot_duration

        scene_rows.append({
            "scene": scene_index,
            "kind": kind,
            "start": round(scene_start, 3),
            "narration_seconds": round(scene_duration, 3),
            "visual_seconds": round(visual_frames / float(fps), 3),
            "shots": scene_shot_ids,
            "fill": fill,
            "sources": sorted({str(item["source"]) for item in scene_sources}) or None,
            "reused_from_scene": scene.get("reused_footage_from_scene"),
        })

    summary = {
        "version": EDIT_VERSION,
        "shots": len(shots),
        "scenes": len(scene_rows),
        "cuts": max(0, len(shots) - len(scene_rows)),
        "transitions": max(0, len(scene_rows) - 1),
        "crossfades": sum(1 for shot in shots if shot["transition"] != "cut"),
        "slow_motion_shots": sum(1 for shot in shots if shot["speed"] < 0.999),
        "fit_fill_shots": sum(1 for shot in shots if shot["fill"] == FIT_MODE),
        "cover_fill_shots": sum(1 for shot in shots if shot["fill"] == COVER_MODE),
        "cutaway_scenes": sum(
            1 for row in scene_rows if row.get("sources") and len(row["sources"]) > 1
        ),
        "reused_sources": sorted({
            str(scene.get("media_file"))
            for scene in scenes
            if scene.get("reused_footage_from_scene") is not None
        }),
        "motions": {
            motion: sum(1 for shot in shots if shot["motion"] == motion)
            for motion in MOTIONS
        },
    }
    return {
        "version": EDIT_VERSION,
        "fps": fps,
        "width": width,
        "height": height,
        "transition_seconds": round(transition, 3),
        "transition_style": transition_style,
        "shots": shots,
        "scene_rows": scene_rows,
        "summary": summary,
    }


def write_edit_plan(edit_plan, path):
    Path(path).write_text(
        json.dumps(edit_plan, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return Path(path)


def scene_visual_durations(edit_plan):
    """Assembled length of every scene file (narration length + transition)."""
    return [float(row["visual_seconds"]) for row in edit_plan["scene_rows"]]


# ------------------------------------------------------------------
# rendering
# ------------------------------------------------------------------


def _run(command, run_command=None):
    if run_command is not None:
        run_command(command)
        return
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()[-12:]
        raise RuntimeError(
            "FFmpeg failed:\n" + "\n".join(tail) + "\nCommand: " + " ".join(command)
        )


def _motion_expressions(shot, fps):
    """Zoom/pan expressions for zoompan (``on`` = output frame index).

    The shot's ``punch_in`` is its rung on the shot-size ladder and is the
    *base* zoom of the move, not a multiplier on the travel: a 1.35 detail
    shot is framed 35% tighter than a 1.00 wide shot for its whole length.
    """
    frames = max(1, _frames(shot["duration"], fps))
    last = max(1, frames - 1)
    base = max(1.0, float(shot.get("punch_in") or 1.0))
    travel = 0.09
    motion = shot.get("motion") or "push_in"
    if motion == "push_in":
        zoom = f"{base:.4f}+{travel:.4f}*on/{last}"
        x = "iw/2-(iw/zoom/2)"
    elif motion == "pull_out":
        zoom = f"{base + travel:.4f}-{travel:.4f}*on/{last}"
        x = "iw/2-(iw/zoom/2)"
    elif motion == "pan_right":
        zoom = f"{base + travel * 0.6:.4f}"
        x = f"(iw-iw/zoom)*(on/{last})"
    elif motion == "pan_left":
        zoom = f"{base + travel * 0.6:.4f}"
        x = f"(iw-iw/zoom)*(1-on/{last})"
    else:  # drift
        zoom = f"{base + travel * 0.36:.4f}"
        x = f"(iw-iw/zoom)*(0.5+0.28*(on/{last}-0.5))"
    y = "ih/2-(ih/zoom/2)"
    return zoom, x, y


def footage_shot_filter(shot, *, width, height, fps, blur_sigma=40):
    """Filter graph that fills a 9:16 canvas with a moving camera."""
    speed = max(0.05, float(shot.get("speed") or 1.0))
    zoom, x_expr, y_expr = _motion_expressions(shot, fps)

    if shot.get("fill") == FIT_MODE:
        # The whole picture stays visible on a soft blurred fill of itself, so a
        # map or a very wide shot is neither cropped nor letterboxed in black.
        fg_width = int(round(width * 0.96))
        return (
            f"[0:v]setpts=PTS/{speed:.6f},fps={fps},split=2[bg0][fg0];"
            f"[bg0]scale={width}:{height}:force_original_aspect_ratio=increase:"
            "flags=lanczos,"
            f"crop={width}:{height},gblur=sigma={blur_sigma},"
            "eq=brightness=-0.06:saturation=0.85,"
            f"zoompan=z='{zoom}':x='{x_expr}':y='{y_expr}':d=1:"
            f"s={width}x{height}:fps={fps}[bg];"
            f"[fg0]scale={fg_width}:-2:force_original_aspect_ratio=decrease:"
            "flags=lanczos[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2:format=auto[ov];"
            "[ov]setsar=1,format=yuv420p[v]"
        )

    # Cover: crop the source to 9:16 first (subject biased when a verified crop
    # plan exists), then let zoompan add the camera move inside that window.
    canvas_width = int(round(width * 1.125 / 2.0)) * 2
    canvas_height = int(round(height * 1.125 / 2.0)) * 2
    bias = min(0.99, max(0.01, float(shot.get("crop_bias") or 0.5)))
    return (
        f"[0:v]setpts=PTS/{speed:.6f},fps={fps},"
        f"scale={canvas_width}:{canvas_height}:force_original_aspect_ratio=increase:"
        "flags=lanczos,"
        f"crop={canvas_width}:{canvas_height}:"
        f"(iw-{canvas_width})*{bias:.4f}:(ih-{canvas_height})/2,"
        f"zoompan=z='{zoom}':x='{x_expr}':y='{y_expr}':d=1:"
        f"s={width}x{height}:fps={fps},"
        "setsar=1,format=yuv420p[v]"
    )


def render_footage_shot(
    shot,
    output,
    *,
    width=1080,
    height=1920,
    fps=30,
    preset="veryfast",
    crf="20",
    blur_sigma=40,
    run_command=None,
):
    """Render one moving shot from an approved clip."""
    source = shot.get("source")
    if not source or not Path(str(source)).is_file():
        raise RuntimeError(f"Shot {shot.get('index')} points at missing footage: {source}")
    duration = max(0.2, float(shot["duration"]))
    speed = max(0.05, float(shot.get("speed") or 1.0))
    in_point = max(0.0, float(shot.get("in_point") or 0.0))
    input_seconds = duration * speed
    graph = footage_shot_filter(
        shot, width=width, height=height, fps=fps, blur_sigma=blur_sigma
    )
    command = [
        "ffmpeg", "-y",
        "-ss", f"{in_point:.3f}",
        "-t", f"{input_seconds + 0.30:.3f}",
        "-i", str(source),
        "-an",
        "-filter_complex", graph,
        "-map", "[v]",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-r", str(fps),
        "-movflags", "+faststart",
        str(output),
    ]
    _run(command, run_command)
    return Path(output)


def panel_shot_filter(shot, *, width=1080, height=1920, fps=30):
    """Filter graph for one MM25 panel-stack shot.

    Every panel is rebuilt window by window from the sentence map: in a
    window owned by the panel, its clip plays (advancing a per-panel
    playhead, slowed by the panel's speed when the clip is short); in
    every other window the panel holds one frozen frame of its clip
    (tpad clone). The three rebuilt panels are scaled to their stack
    cells and vstacked onto the full canvas.
    """
    panels = shot["panels"]
    windows = shot["panel_windows"]
    geometry = panel_geometry(width, height, len(panels))
    parts = []
    panel_labels = []
    for p_index, panel in enumerate(panels):
        panel_w, panel_h = geometry[p_index][2], geometry[p_index][3]
        speed = max(0.05, float(panel.get("speed") or 1.0))
        bias = min(0.99, max(0.01, float(panel.get("crop_bias") or 0.5)))
        playhead = float(panel.get("in_point") or 0.0)
        freeze = float(panel.get("freeze_point") or 0.0)
        split_labels = [f"p{p_index}s{k}" for k in range(len(windows))]
        parts.append(
            f"[{p_index}:v]split={len(windows)}"
            + "".join(f"[{label}]" for label in split_labels)
        )
        scale_crop = (
            f"scale={panel_w}:{panel_h}:force_original_aspect_ratio=increase:"
            "flags=lanczos,"
            f"crop={panel_w}:{panel_h}:(iw-{panel_w})*{bias:.4f}:"
            f"(ih-{panel_h})/2,setsar=1"
        )
        piece_labels = []
        for k, window in enumerate(windows):
            duration = max(
                0.05, float(window["end"]) - float(window["start"])
            )
            label = f"p{p_index}w{k}"
            if int(window["panel"]) == p_index:
                source_seconds = duration * speed
                parts.append(
                    f"[{split_labels[k]}]trim=start={playhead:.3f}:"
                    f"duration={source_seconds:.3f},"
                    f"setpts=PTS/{speed:.6f},fps={fps},{scale_crop},"
                    f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,"
                    f"format=yuv420p[{label}]"
                )
                playhead += source_seconds
            else:
                parts.append(
                    f"[{split_labels[k]}]trim=start={freeze:.3f}:"
                    f"duration={1.0 / float(fps):.4f},setpts=PTS-STARTPTS,"
                    f"fps={fps},{scale_crop},"
                    f"tpad=stop_mode=clone:stop_duration={duration:.3f},"
                    f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,"
                    f"format=yuv420p[{label}]"
                )
            piece_labels.append(f"[{label}]")
        parts.append(
            "".join(piece_labels)
            + f"concat=n={len(windows)}:v=1:a=0[panel{p_index}]"
        )
        panel_labels.append(f"[panel{p_index}]")
    parts.append(
        "".join(panel_labels) + f"vstack=inputs={len(panels)}[v]"
    )
    return ";".join(parts)


def render_panel_shot(
    shot,
    output,
    *,
    width=1080,
    height=1920,
    fps=30,
    preset="veryfast",
    crf="20",
    run_command=None,
):
    """Render one MM25 panel-stack shot from its three approved clips."""
    panels = shot.get("panels") or []
    if len(panels) != PANEL_COUNT:
        raise RuntimeError(
            f"Panel shot {shot.get('index')} does not carry {PANEL_COUNT} panels."
        )
    for panel in panels:
        source = panel.get("source")
        if not source or not Path(str(source)).is_file():
            raise RuntimeError(
                f"Panel shot {shot.get('index')} points at missing footage: {source}"
            )
    duration = max(0.2, float(shot["duration"]))
    graph = panel_shot_filter(shot, width=width, height=height, fps=fps)
    inputs = []
    for panel in panels:
        inputs += ["-i", str(panel["source"])]
    command = [
        "ffmpeg", "-y", *inputs,
        "-filter_complex", graph,
        "-map", "[v]",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-r", str(fps),
        "-movflags", "+faststart",
        str(output),
    ]
    _run(command, run_command)
    return Path(output)


def render_still_shot(
    shot,
    output,
    *,
    width=1080,
    height=1920,
    fps=30,
    preset="veryfast",
    crf="20",
    blur_sigma=40,
    run_command=None,
):
    """Render a credited still as a slow cinematic shot (no black bars)."""
    source = shot.get("source")
    if not source or not Path(str(source)).is_file():
        raise RuntimeError(f"Still {shot.get('index')} is missing: {source}")
    duration = max(0.5, float(shot["duration"]))
    still = dict(shot)
    still["speed"] = 1.0
    # MM26: honour the fill the edit plan assigned (plan_shots gives a
    # landscape still the full-bleed cover crop); only a shot carrying
    # no plan fill falls back to the old blurred-fit treatment.
    still["fill"] = shot.get("fill") or FIT_MODE
    # MM19: keep the motion the edit plan assigned to this shot. The old
    # code forced every still shot to push_in, so splitting a long still
    # into several shots still showed one identical move end to end.
    still["motion"] = shot.get("motion") or "push_in"
    graph = footage_shot_filter(
        still, width=width, height=height, fps=fps, blur_sigma=blur_sigma
    )
    command = [
        "ffmpeg", "-y",
        "-loop", "1",
        "-framerate", str(fps),
        "-i", str(source),
        "-t", f"{duration:.3f}",
        "-filter_complex", graph,
        "-map", "[v]",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-r", str(fps),
        "-movflags", "+faststart",
        str(output),
    ]
    _run(command, run_command)
    return Path(output)


def concat_clips(files, output, run_command=None, width=1080, height=1920, fps=30,
                 preset="veryfast", crf="20"):
    """Join already uniform clips: stream copy, with a re-encode fallback."""
    files = [Path(str(item)) for item in files]
    if not files:
        raise RuntimeError("No clips were produced for this scene.")
    if len(files) == 1:
        shutil.copyfile(files[0], output)
        return Path(output)
    listing = Path(str(output)).with_suffix(".txt")
    listing.write_text(
        "".join(f"file '{item.resolve()}'\n" for item in files), encoding="utf-8"
    )
    try:
        _run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(listing), "-c", "copy", str(output),
        ], run_command)
        if Path(output).is_file() and Path(output).stat().st_size > 0:
            return Path(output)
    except Exception:
        pass
    # Same-size clips that do not stream-copy cleanly are joined by the concat
    # filter instead of aborting the whole render.
    inputs = []
    for item in files:
        inputs += ["-i", str(item)]
    labels = "".join(f"[{index}:v]" for index in range(len(files)))
    _run([
        "ffmpeg", "-y", *inputs,
        "-filter_complex",
        f"{labels}concat=n={len(files)}:v=1:a=0[out]",
        "-map", "[out]",
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-r", str(fps),
        "-movflags", "+faststart", str(output),
    ], run_command)
    return Path(output)


def assemble_film(
    scene_files,
    scene_durations,
    output,
    *,
    total_duration,
    transition=0.30,
    transition_style="fade",
    fps=30,
    preset="veryfast",
    crf="19",
    grade=True,
    run_command=None,
):
    """Cross-fade the scene files into one graded picture master."""
    scene_files = [str(item) for item in scene_files]
    durations = [float(item) for item in scene_durations]
    if not scene_files:
        raise RuntimeError("No scene files were rendered.")
    if len(scene_files) != len(durations):
        raise RuntimeError("Scene files and durations do not match.")

    inputs = []
    for path in scene_files:
        inputs += ["-i", path]

    # Every input is forced to the same constant frame rate and timebase: the
    # stream-copied scene joins can otherwise leave a timebase xfade refuses.
    parts = [
        f"[{index}:v]setpts=PTS-STARTPTS,fps={fps},settb=AVTB,"
        f"format=yuv420p[v{index}]"
        for index in range(len(scene_files))
    ]
    label = "v0"
    offset = 0.0
    for index in range(1, len(scene_files)):
        # MM18: a cross-fade may never be longer than either neighbour. A
        # segment shorter than the transition would leave xfade without
        # real frames on one side of the blend; shortening the fade keeps
        # every transition frame a mix of the two segments' own pictures
        # instead of padding the window with black.
        step = max(0.0, min(transition, durations[index - 1], durations[index]))
        offset += max(0.0, durations[index - 1] - step)
        next_label = f"x{index}"
        parts.append(
            f"[{label}][v{index}]xfade=transition={transition_style}:"
            f"duration={step:.3f}:offset={offset:.3f}[{next_label}]"
        )
        label = next_label
    parts.append(f"[{label}]" + (GRADE_FILTER if grade else "null") + "[out]")

    _run([
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(parts),
        "-map", "[out]",
        "-t", f"{max(0.2, float(total_duration)):.3f}",
        "-an",
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-r", str(fps),
        "-movflags", "+faststart",
        str(output),
    ], run_command)
    return Path(output)
