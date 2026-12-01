"""Cinematic edit engine: shot planning, camera moves and transitions.

The renderer used to play exactly one clip for a whole scene and then join the
scene files with ``-c copy``. That is why the delivered film looked like raw
footage with narration on top: a single static shot for six or eight seconds,
hard cuts between clips whose aspect ratios did not match, and a clip that
restarted from its first frame whenever it was reused or too short.

This module turns the same approved footage into an edit:

* a scene is cut into several shots, each starting at a different point of the
  clip, so the viewer never sees the same frames twice in a row;
* a clip shorter than its shot is slowed down (a natural speed ramp) instead of
  being looped from black frame one;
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

EDIT_VERSION = "mm11"

# A scene change is a short cross-fade; shots inside a scene stay hard cuts.
DEFAULT_TRANSITION_SECONDS = 0.30
DEFAULT_SHOT_SECONDS = 2.4
DEFAULT_MAX_SHOTS = 5
MIN_SHOT_SECONDS = 1.05
MAX_SHOTS = 6

# Motion vocabulary, cycled deterministically so neighbouring shots differ.
MOTIONS = ("push_in", "pan_right", "pull_out", "pan_left", "drift")

# One look for the whole film: slightly richer contrast/saturation and a gentle
# sharpen after the 9:16 conversion.
GRADE_FILTER = (
    "eq=contrast=1.05:saturation=1.06:gamma=0.99,"
    "unsharp=5:5:0.35:5:5:0.0"
)

COVER_MODE = "cover"
FIT_MODE = "fit"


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
    plan = scene.get("smart_vertical_reframe")
    if not isinstance(plan, dict):
        return 0.5
    points = plan.get("points")
    if not isinstance(points, list) or not points:
        return 0.5
    values = []
    for point in points:
        try:
            values.append(float(point.get("x")))
        except (TypeError, ValueError, AttributeError):
            continue
    if not values:
        return 0.5
    return min(0.98, max(0.02, sum(values) / len(values)))


def _fill_mode(scene, info):
    """How the source fills the vertical frame."""
    if scene_visual_kind(scene) == "reference_image":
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
):
    """Turn scenes into an ordered shot list with camera moves.

    ``probe(path)`` must return ``{"duration", "width", "height", "window"}``.
    Every scene's visual length is extended by ``transition`` so the scene
    cross-fades without stealing time from the narration: in the assembled film
    scene *k* still starts exactly at its planned time.
    """
    transition = max(0.0, float(transition))
    shot_seconds = max(0.4, float(shot_seconds))
    scenes = list((plan or {}).get("scenes") or [])
    shots = []
    scene_rows = []
    used_starts = {}
    used_points = {}
    motion_index = 0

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

        count = (
            shot_count(scene_duration, shot_seconds, max_shots)
            if kind == "footage"
            else 1
        )
        frame_splits = _split_frames(visual_frames, count)
        fill = _fill_mode(scene, info)
        bias = _crop_bias(scene)
        window_start, window_end = _window_for(info, scene_duration)
        usable = max(0.0, window_end - window_start)

        scene_shot_ids = []
        cursor = scene_start
        for local, frames in enumerate(frame_splits, 1):
            shot_duration = frames / float(fps)
            speed = 1.0
            in_point = window_start
            if kind == "footage" and usable > 0.0:
                needed = shot_duration
                if usable >= needed * 1.02:
                    free = usable - needed
                    offset = free * (local - 1) / max(1, count - 1)
                    if scene.get("reused_footage_from_scene") is not None:
                        # A clip standing in for a second scene must not replay
                        # the frames it already showed there: its shots start in
                        # the back half of the clip.
                        offset = min(free, free * (0.55 + 0.15 * (local - 1)))
                    reuses = used_starts.get(source, 0)
                    if reuses:
                        # The same clip appears in another scene: start at a
                        # different part of the clip instead of the same frame.
                        jitter = free * ((reuses * 0.37) % 1.0)
                        offset = min(free, offset + jitter)
                    in_point = window_start + offset
                else:
                    # Slow the clip down to cover the shot: never loop it back
                    # to its first frame inside the same shot.
                    speed = max(0.35, min(1.0, usable / max(0.1, needed)))
                    free = max(0.0, usable - needed * speed)
                    offset = free * (local - 1) / max(1, count - 1)
                    in_point = window_start + offset
            # The same source can appear in several scenes (discovery falls back
            # to an already verified clip). Never start two shots on the same
            # frame: nudge the in-point until it is a genuinely different view.
            if kind == "footage" and usable > 0.0:
                points = used_points.setdefault(source, [])
                free = max(0.0, usable - shot_duration * speed)
                if free > 0.001:
                    # A clip standing in for a second scene keeps its shots in
                    # the back half, so it never replays the frames its first
                    # scene already showed.
                    floor = (
                        free * 0.5
                        if scene.get("reused_footage_from_scene") is not None
                        else 0.0
                    )
                    span = max(0.1, free - floor + 0.1)
                    for _ in range(12):
                        if not any(abs(in_point - other) < 0.75 for other in points):
                            break
                        offset = (in_point - window_start - floor) % span
                        in_point = window_start + max(floor, min(free, floor + offset))
                points.append(in_point)
            used_starts[source] = used_starts.get(source, 0) + 1

            motion = MOTIONS[motion_index % len(MOTIONS)]
            motion_index += 1
            if not shots:
                motion = "push_in"
            # Alternate shot sizes: a tighter framing on every other shot reads
            # as intentional editing rather than a frozen camera.
            punch = 1.06 if (len(shots) % 2 == 1) else 1.0

            shot = {
                "index": len(shots) + 1,
                "scene": scene_index,
                "shot_in_scene": local,
                "scene_start": round(scene_start, 3),
                "start": round(cursor, 3),
                "duration": round(shot_duration, 4),
                "kind": kind,
                "source": source if kind in ("footage", "reference_image") else None,
                "in_point": round(in_point, 3),
                "speed": round(speed, 4),
                "motion": motion,
                "punch_in": punch,
                "fill": fill,
                "crop_bias": round(bias, 4),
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
    """Zoom/pan expressions for zoompan (``on`` = output frame index)."""
    frames = max(1, _frames(shot["duration"], fps))
    last = max(1, frames - 1)
    amount = 0.09 * float(shot.get("punch_in") or 1.0)
    motion = shot.get("motion") or "push_in"
    if motion == "push_in":
        zoom = f"1+{amount:.4f}*on/{last}"
        x = "iw/2-(iw/zoom/2)"
    elif motion == "pull_out":
        zoom = f"{1.0 + amount:.4f}-{amount:.4f}*on/{last}"
        x = "iw/2-(iw/zoom/2)"
    elif motion == "pan_right":
        zoom = f"{1.0 + amount:.4f}"
        x = f"(iw-iw/zoom)*(on/{last})"
    elif motion == "pan_left":
        zoom = f"{1.0 + amount:.4f}"
        x = f"(iw-iw/zoom)*(1-on/{last})"
    else:  # drift
        zoom = f"{1.0 + amount * 0.6:.4f}"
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
    still["fill"] = FIT_MODE
    still["motion"] = "push_in"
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
        offset += max(0.0, durations[index - 1] - transition)
        next_label = f"x{index}"
        parts.append(
            f"[{label}][v{index}]xfade=transition={transition_style}:"
            f"duration={transition:.3f}:offset={offset:.3f}[{next_label}]"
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
