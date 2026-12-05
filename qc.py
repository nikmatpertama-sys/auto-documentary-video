"""MM6 quality-control gate for the rendered vertical documentary.

Every check returns an explicit status so a run can never report success just
because FFmpeg exited 0. Critical failures raise; non-critical findings are
recorded in ``qc_report.json``.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import script_cta

MIN_DURATION = 70.0
EXPECTED_WIDTH = 1080
EXPECTED_HEIGHT = 1920
MIN_AUDIO_MEAN_DB = -38.0  # catches a silent / near-silent mix
MAX_AUDIO_PEAK_DB = -0.1   # catches clipping

# Tahap 4 frame review: a contact sheet is sampled every 1-2 seconds, plus
# explicit frames at scene boundaries and planned action points.
SAMPLE_INTERVAL_SECONDS = 1.5
MIN_FRAME_LUMA = 8.0          # mean Y below this is a candidate black frame
MIN_FRAME_SPREAD = 2.5        # ...unless the frame still carries detail
MIN_VISIBLE_LUMA = 12.0       # dim frames are reported, not failed
DUPLICATE_FRAME_DISTANCE = 2.5  # 8x8 signature distance treated as a repeat
MAX_DUPLICATE_RATIO = 0.35      # above this the cut is repeating itself
MAX_NONADJACENT_DUPLICATE_RATIO = 0.05  # same picture again later in the film
UNPLANNED_SILENCE_SECONDS = 2.0

# The render opens and closes with a deliberate fade against black. Those
# bookends make the first and last moments of the picture genuinely black, so
# the frame review must not report them as a broken render. main.py renders the
# fades from these same two values, keeping render and gate in sync.
FADE_IN_SECONDS = 0.35
FADE_OUT_SECONDS = 0.7


def _ffprobe_json(path, args):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-of", "json", *args, str(path)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {result.stderr[-800:]}")
    return json.loads(result.stdout or "{}")


def probe_media(path):
    data = _ffprobe_json(
        path,
        [
            "-show_entries",
            "stream=codec_type,width,height,r_frame_rate,duration:format=duration",
        ],
    )
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fps = 0.0
    raw_rate = str(video.get("r_frame_rate") or "0/1")
    try:
        num, den = raw_rate.split("/", 1)
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    duration = 0.0
    for candidate in (video.get("duration"), (data.get("format") or {}).get("duration")):
        try:
            duration = float(candidate)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue
    return {
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "fps": round(fps, 3),
        "duration": round(duration, 3),
        "has_audio": audio is not None,
    }


def probe_loudness(path):
    """Return mean/max volume in dBFS using FFmpeg volumedetect."""
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-vn", "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    text = (result.stderr or "") + (result.stdout or "")
    mean = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", text)
    peak = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?) dB", text)
    return {
        "mean_db": float(mean.group(1)) if mean else None,
        "peak_db": float(peak.group(1)) if peak else None,
    }


def probe_loudness_lufs(path):
    """Integrated loudness (LUFS) and true peak via loudnorm measurement.

    MM31 (audio post skill): the render normalises to -14 LUFS; QC records
    the measured value as a metric (no hard gate this round) so a mix that
    drifts quiet or hot is visible in the report instead of discovered by
    ear. Non-finite measurements (silence) are recorded as None.
    """
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-vn", "-af", "loudnorm=I=-14:TP=-1.5:LRA=9:print_format=json",
         "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    text = result.stderr or ""
    match = re.search(r'"input_i"\s*:\s*"(-?[\d.]+|-inf)"', text)
    peak = re.search(r'"input_tp"\s*:\s*"(-?[\d.]+|-inf)"', text)

    def _finite(found):
        if not found or found.group(1) == "-inf":
            return None
        value = float(found.group(1))
        return value if math.isfinite(value) else None

    return {
        "integrated_lufs": _finite(match),
        "true_peak_dbtp": _finite(peak),
    }


def vo_free_windows(timeline, duration, min_window=0.4):
    """Timeline windows with no voiceover, from the plan's VO track items."""
    items = (
        ((timeline or {}).get("tracks") or {}).get("voiceover") or {}
    ).get("items") or []
    spans = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            start = float(item.get("start") or 0)
            end = float(item.get("end") or 0)
        except (TypeError, ValueError):
            continue
        if end > start:
            spans.append((start, end))
    spans.sort()
    windows = []
    cursor = 0.0
    for start, end in spans:
        if start - cursor >= min_window:
            windows.append((cursor, start))
        cursor = max(cursor, end)
    total = float(duration or 0)
    if total and total - cursor >= min_window:
        windows.append((cursor, total))
    return windows


# MM33 Bagian D: audio levels are RELATIVE targets, measured on the
# final mix — the music bed must sit at 20% of the voice-over level
# and the accent SFX at 50% below it (the user's numbers). In dB:
# 20% = -13.98 dB, 50% = -6.02 dB. A miss is a warning (the film is
# degraded), never a silent pass, and the detail line carries the
# measured numbers.
MUSIC_VO_RATIO_TARGET_DB = -13.98
SFX_VO_RATIO_TARGET_DB = -6.02
AUDIO_RATIO_TOLERANCE_DB = 3.0


def _window_levels(path, windows, peak=False, limit=6):
    """Energy-averaged mean (or max peak) level over time windows."""
    energy = 0.0
    weight = 0.0
    measured = 0
    best_peak = None
    for start, end in windows[:limit]:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats",
             "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
             "-i", str(path), "-vn", "-af", "volumedetect",
             "-f", "null", "-"],
            capture_output=True,
            text=True,
        )
        text = (result.stderr or "") + (result.stdout or "")
        if peak:
            found = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?) dB", text)
            if found:
                value = float(found.group(1))
                best_peak = value if best_peak is None else max(best_peak, value)
                measured += 1
            continue
        found = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", text)
        if not found:
            continue
        level = float(found.group(1))
        span = end - start
        energy += (10.0 ** (level / 10.0)) * span
        weight += span
        measured += 1
    if peak:
        return best_peak, measured
    if not measured or weight <= 0:
        return None, 0
    return round(10.0 * math.log10(energy / weight), 2), measured


def probe_vo_level(path, timeline=None, duration=None):
    """Mean level of the final mix inside VO-ACTIVE windows (MM33).

    The complement of the music bed's voice-free windows: this is the
    reference level every relative audio target is measured against.
    """
    free = vo_free_windows(timeline, duration)
    total = float(duration or 0)
    active = []
    cursor = 0.0
    for start, end in free:
        if start - cursor >= 0.8:
            active.append((cursor, start))
        cursor = max(cursor, end)
    if total and total - cursor >= 0.8:
        active.append((cursor, total))
    if not active and total:
        active = [(0.0, total)]
    level, measured = _window_levels(path, active)
    return {"vo_level_db": level, "vo_windows": measured}


# Accent kinds carry the punctuation of the film; whooshes are
# transitions and deliberately sit below them (MM33 Bagian D).
SFX_ACCENT_KINDS = ("riser", "impact", "fact_hit", "sting", "chapter_hit")


def probe_sfx_accent_level(path, timeline=None):
    """Loudest accent-SFX peak in the final mix, at the known times.

    The timeline records every mixed SFX event with its timestamp, so
    QC measures the mix in a short window around each accent event
    instead of guessing where the effects are.
    """
    items = (
        ((timeline or {}).get("tracks") or {}).get("sound_effects") or {}
    ).get("items") or []
    windows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("kind") or "") not in SFX_ACCENT_KINDS:
            continue
        try:
            at = float(item.get("at") or 0)
        except (TypeError, ValueError):
            continue
        windows.append((max(0.0, at - 0.05), at + 0.5))
    if not windows:
        return {"sfx_accent_level_db": None, "sfx_accent_windows": 0}
    level, measured = _window_levels(path, windows, peak=True, limit=12)
    return {"sfx_accent_level_db": level, "sfx_accent_windows": measured}


def probe_music_bed_level(path, timeline=None, duration=None):
    """Mean level of the final mix inside voice-free windows (MM31).

    The music bed is ducked under the narration, so its presence is
    measured where the voice is absent - the opening, the gaps between
    sentences and the closing card. A Fase B film whose bed is missing or
    buried shows up here as silence-level numbers instead of a plausible
    "music: bundled track" line in the report. Metric only, no gate.
    SFX events may add energy inside a window; that is acceptable for a
    presence metric and noted here so nobody over-reads the number.
    """
    windows = vo_free_windows(timeline, duration)
    if not windows:
        return {"music_bed_level_db": None, "music_bed_windows": 0}
    energy = 0.0
    weight = 0.0
    measured = 0
    for start, end in windows[:6]:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats",
             "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
             "-i", str(path), "-vn", "-af", "volumedetect",
             "-f", "null", "-"],
            capture_output=True,
            text=True,
        )
        text = (result.stderr or "") + (result.stdout or "")
        mean = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", text)
        if not mean:
            continue
        level = float(mean.group(1))
        span = end - start
        energy += (10.0 ** (level / 10.0)) * span
        weight += span
        measured += 1
    if not measured or weight <= 0:
        return {"music_bed_level_db": None, "music_bed_windows": 0}
    return {
        "music_bed_level_db": round(10.0 * math.log10(energy / weight), 2),
        "music_bed_windows": measured,
    }


def detect_black_frames(path, min_duration=0.5, pixel_threshold=0.10):
    """Count black stretches; a long black gap means a broken render."""
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
            "-vf", f"blackdetect=d={min_duration}:pix_th={pixel_threshold}",
            "-an", "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
    )
    text = (result.stderr or "") + (result.stdout or "")
    windows = re.findall(
        r"black_start:(\d+(?:\.\d+)?) black_end:(\d+(?:\.\d+)?)", text
    )
    return [
        {"start": float(start), "end": float(end), "duration": round(float(end) - float(start), 3)}
        for start, end in windows
    ]


def _safe_float(value):
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def probe_container(path):
    data = _ffprobe_json(path, ["-show_streams", "-show_format"])
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    container = data.get("format") or {}

    def parse_rate(raw):
        try:
            numerator, denominator = str(raw or "0/1").split("/", 1)
            return round(float(numerator) / float(denominator or 1), 3)
        except (ValueError, ZeroDivisionError):
            return 0.0

    return {
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"),
        "pix_fmt": video.get("pix_fmt"),
        "sample_aspect_ratio": video.get("sample_aspect_ratio") or "1:1",
        "fps": parse_rate(video.get("avg_frame_rate") or video.get("r_frame_rate")),
        "video_duration": _safe_float(video.get("duration")),
        "audio_duration": _safe_float(audio.get("duration")),
        "container": container.get("format_name"),
        "bit_rate": _safe_float(container.get("bit_rate")),
    }


def sample_frame_signatures(path, interval=SAMPLE_INTERVAL_SECONDS):
    """Periodic 8x8 grey signatures: one decode pass, no extra dependency."""
    binary = shutil.which("ffmpeg")
    if not binary or not Path(path).is_file():
        return []
    interval = max(0.2, float(interval))
    result = subprocess.run(
        [binary, "-v", "error", "-i", str(path),
         "-vf", "fps=1/{:.4f},scale=8:8,format=gray".format(interval),
         "-f", "rawvideo", "-"],
        capture_output=True,
    )
    data = result.stdout or b""
    samples = []
    for index in range(len(data) // 64):
        block = data[index * 64:(index + 1) * 64]
        samples.append({
            "time": round(index * interval, 3),
            "mean": round(sum(block) / 64.0, 2),
            "signature": block,
        })
    return samples


def _signature_distance(first, second):
    return sum(abs(a - b) for a, b in zip(first, second)) / float(len(first) or 1)


def _signature_spread(signature):
    """Contrast inside the sampled frame: 0 for a flat (empty) picture."""
    values = list(signature or b"")
    if len(values) < 2:
        return 0.0
    average = sum(values) / float(len(values))
    variance = sum((value - average) ** 2 for value in values) / float(len(values))
    return variance ** 0.5


def analyze_frame_samples(
    samples,
    duration=None,
    interval=SAMPLE_INTERVAL_SECONDS,
    fade_in=FADE_IN_SECONDS,
    fade_out=FADE_OUT_SECONDS,
):
    """Classify sampled frames: empty/black, and how much the picture repeats.

    ``duration`` lets the review separate a genuinely broken frame from the
    deliberate fade-in/fade-out bookends. ``fps=1/interval`` assigns a frame to
    the nearest sample slot, so a sample labelled with a slot start can show a
    picture from up to half a slot later; a slot therefore counts as a bookend
    when any part of it overlaps a fade window.
    """
    samples = list(samples or [])
    half_slot = max(0.0, float(interval)) / 2.0
    bookend_frames = []
    dark = []
    for item in samples:
        empty = (
            item["mean"] < MIN_FRAME_LUMA
            and _signature_spread(item["signature"]) < MIN_FRAME_SPREAD
        )
        if not empty:
            continue
        # A dark sample is only "empty" when it has no detail at all; a
        # deliberately dark infographic still carries text and panels. Without
        # the film's duration there is no known bookend to excuse.
        in_bookend = False
        if duration is not None:
            in_bookend = (
                float(item["time"]) < float(fade_in) + half_slot
                or float(item["time"]) + half_slot > float(duration) - float(fade_out)
            )
        if in_bookend:
            bookend_frames.append(item["time"])
        else:
            dark.append(item["time"])
    low_light = [item["time"] for item in samples if item["mean"] < MIN_VISIBLE_LUMA]
    distances = []
    duplicates = []
    for previous, current in zip(samples, samples[1:]):
        distance = _signature_distance(previous["signature"], current["signature"])
        distances.append(round(distance, 3))
        if distance < DUPLICATE_FRAME_DISTANCE:
            duplicates.append([previous["time"], current["time"]])
    ratio = (len(duplicates) / float(len(distances))) if distances else 0.0
    # MM17: adjacent-only comparison cannot see a clip replayed later in the
    # film - a Ken Burns move makes consecutive samples differ just enough,
    # and run #168 replayed scene 1's clip as scene 2 (and scene 4's as
    # scene 6) without any adjacent pair repeating. Compare every pair of
    # samples that are not neighbours: a near-identical pair far apart is
    # the same picture shown twice.
    nonadjacent_pairs = []
    nonadjacent_total = 0
    for first_index, first in enumerate(samples):
        for second in samples[first_index + 2:]:
            nonadjacent_total += 1
            distance = _signature_distance(first["signature"], second["signature"])
            if distance < DUPLICATE_FRAME_DISTANCE:
                nonadjacent_pairs.append([first["time"], second["time"]])
    nonadjacent_ratio = (
        len(nonadjacent_pairs) / float(nonadjacent_total)
    ) if nonadjacent_total else 0.0
    return {
        "samples": len(samples),
        "dark_frames": dark,
        "bookend_frames": bookend_frames,
        "low_light_frames": low_light,
        "duplicate_pairs": duplicates[:40],
        "duplicate_ratio": round(ratio, 3),
        "nonadjacent_duplicate_pairs": nonadjacent_pairs[:40],
        "nonadjacent_duplicate_ratio": round(nonadjacent_ratio, 3),
        "min_mean_luma": min([item["mean"] for item in samples], default=None),
        "mean_luma": round(sum(item["mean"] for item in samples) / len(samples), 2) if samples else None,
        "mean_spread": round(
            sum(_signature_spread(item["signature"]) for item in samples) / len(samples), 2
        ) if samples else None,
    }


# MM27: the MM26 panel-companion metric (panel_active_duplicate_ratio)
# was removed together with the 3-panel stack itself; the whole-frame
# duplicate ratio is again the only repetition measurement.


def build_contact_sheet(video, path, duration, interval=SAMPLE_INTERVAL_SECONDS, columns=6):
    """Tile one frame every 1-2 seconds into a single review image."""
    binary = shutil.which("ffmpeg")
    if not binary or not Path(video).is_file() or not duration:
        return None
    interval = max(0.2, float(interval))
    expected = max(1, int(math.floor(float(duration) / interval)) + 1)
    rows = max(1, int(math.ceil(expected / float(columns))))
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        binary, "-y", "-v", "error", "-i", str(video),
        "-vf", "fps=1/{:.4f},scale=216:384,tile={}x{}:padding=4:margin=4".format(
            interval, columns, rows),
        "-frames:v", "1", "-q:v", "3", str(destination),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not destination.is_file():
        return None
    return destination


def _default_key_timestamps(timeline, duration):
    timestamps = []
    for item in (((timeline or {}).get("tracks") or {}).get("video") or {}).get("items") or []:
        start = float(item.get("start") or 0)
        end = float(item.get("end") or 0)
        timestamps.append(round(start + 0.2, 3))
        timestamps.append(round(max(start, end - 0.3), 3))
    if not timestamps and duration:
        timestamps = [round(float(duration) * fraction, 3) for fraction in (0.05, 0.25, 0.5, 0.75, 0.95)]
    unique = []
    for value in timestamps:
        if duration and 0 <= value < float(duration) and value not in unique:
            unique.append(value)
    return unique[:12]


def build_key_frame_sheet(video, path, timestamps, columns=4):
    """Contact sheet of the decisive moments (scene starts and ends)."""
    binary = shutil.which("ffmpeg")
    if not binary or not Path(video).is_file() or not timestamps:
        return None
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="qc_keyframes_") as tmp:
        frames = []
        for index, timestamp in enumerate(timestamps):
            frame_path = Path(tmp) / "key_{:02d}.jpg".format(index)
            result = subprocess.run(
                [binary, "-y", "-v", "error", "-ss", "{:.3f}".format(float(timestamp)),
                 "-i", str(video), "-frames:v", "1",
                 "-vf", "scale=216:384", "-q:v", "3", str(frame_path)],
                capture_output=True, text=True,
            )
            if result.returncode == 0 and frame_path.is_file():
                frames.append(frame_path)
        if not frames:
            return None
        rows = max(1, int(math.ceil(len(frames) / float(columns))))
        tile = subprocess.run(
            [binary, "-y", "-v", "error", "-framerate", "1",
             "-i", str(Path(tmp) / "key_%02d.jpg"),
             "-vf", "tile={}x{}:padding=4:margin=4".format(columns, rows),
             "-frames:v", "1", "-q:v", "3", str(destination)],
            capture_output=True, text=True,
        )
    if tile.returncode != 0 or not destination.is_file():
        return None
    return destination


def detect_decode_errors(path):
    """Decode the whole file; any error line means the file is not clean."""
    binary = shutil.which("ffmpeg")
    if not binary:
        return ["ffmpeg is not available"]
    result = subprocess.run(
        [binary, "-v", "error", "-i", str(path), "-f", "null", "-"],
        capture_output=True, text=True,
    )
    text = (result.stderr or "").strip()
    if not text:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()][:20]


def detect_silence_windows(path, min_duration=1.2, noise_db=-45):
    binary = shutil.which("ffmpeg")
    if not binary:
        return []
    result = subprocess.run(
        [binary, "-hide_banner", "-nostats", "-i", str(path), "-vn",
         "-af", "silencedetect=noise={}dB:d={}".format(noise_db, min_duration),
         "-f", "null", "-"],
        capture_output=True, text=True,
    )
    text = (result.stderr or "") + (result.stdout or "")
    windows = []
    start = None
    for line in text.splitlines():
        start_match = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if start_match:
            start = float(start_match.group(1))
            continue
        end_match = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)", line)
        if end_match and start is not None:
            end = float(end_match.group(1))
            windows.append({"start": round(start, 3), "end": round(end, 3),
                            "duration": round(end - start, 3)})
            start = None
    return windows


def track_events(timeline, track):
    entry = ((timeline or {}).get("tracks") or {}).get(track) or {}
    return list(entry.get("items") or [])


def count_caption_events(captions_path):
    path = Path(captions_path)
    if not path.is_file():
        return 0
    return sum(
        1 for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("Dialogue:")
    )


def run_qc(
    final_path,
    plan,
    voice_duration,
    captions_path="output/captions.ass",
    *,
    timeline=None,
    fps=None,
    output_dir=".",
    build_sheets=True,
    sample_interval=SAMPLE_INTERVAL_SECONDS,
    key_timestamps=None,
    closing_cta_text=None,
    min_duration=None,
):
    """Evaluate the finished file. Critical problems raise RuntimeError."""
    media = probe_media(final_path)
    container = probe_container(final_path)
    loudness = probe_loudness(final_path)
    # MM31 audio metrics: measured integrated loudness (LUFS) and the
    # music bed's level in voice-free windows ride along in the same
    # audio block. Metrics only - no hard gates this round.
    loudness.update(probe_loudness_lufs(final_path))
    loudness.update(
        probe_music_bed_level(final_path, timeline, media["duration"])
    )
    # MM33 Bagian D: the relative levels, measured on this final mix.
    loudness.update(probe_vo_level(final_path, timeline, media["duration"]))
    loudness.update(probe_sfx_accent_level(final_path, timeline))
    vo_level = loudness.get("vo_level_db")
    music_level = loudness.get("music_bed_level_db")
    sfx_level = loudness.get("sfx_accent_level_db")
    loudness["music_ratio_db"] = (
        round(music_level - vo_level, 2)
        if music_level is not None and vo_level is not None else None
    )
    loudness["sfx_ratio_db"] = (
        round(sfx_level - vo_level, 2)
        if sfx_level is not None and vo_level is not None else None
    )
    loudness["music_ratio_target_db"] = MUSIC_VO_RATIO_TARGET_DB
    loudness["sfx_ratio_target_db"] = SFX_VO_RATIO_TARGET_DB
    blacks = detect_black_frames(final_path)
    decode_errors = detect_decode_errors(final_path)
    silence_windows = detect_silence_windows(final_path)
    samples = sample_frame_signatures(final_path, sample_interval)
    frame_review = analyze_frame_samples(
        samples, duration=media["duration"], interval=sample_interval
    )
    caption_events = count_caption_events(captions_path)
    script = str((plan or {}).get("script") or "")
    words = len(script.split())
    scenes = len((plan or {}).get("scenes") or [])

    checks = []

    def add(name, ok, detail, critical=True):
        checks.append({
            "check": name,
            "status": "pass" if ok else ("fail" if critical else "warn"),
            "detail": detail,
        })
        return ok

    add(
        "resolution_1080x1920",
        media["width"] == EXPECTED_WIDTH and media["height"] == EXPECTED_HEIGHT,
        f"{media['width']}x{media['height']}",
    )
    # min_duration defaults to the monolith format floor. Fase B (MM20)
    # passes its own floor: the operator approved the script's length at
    # the human checkpoint, so QC must not re-impose the 70s minimum.
    floor = MIN_DURATION if min_duration is None else float(min_duration)
    add(
        f"duration_minimum_{floor:.0f}s",
        media["duration"] >= floor - 0.05,
        f"{media['duration']:.2f}s (minimum {floor:.0f}s)",
    )
    add(
        "duration_follows_voice_over",
        abs(media["duration"] - float(voice_duration)) <= 1.0,
        f"video {media['duration']:.2f}s vs VO {float(voice_duration):.2f}s",
    )
    add("has_audio_track", media["has_audio"], "audio stream present" if media["has_audio"] else "no audio stream")
    # MM7.5: narration length is not a rule; the closing CTA is.
    # MM20: the two-phase format closes with the operator's exact comment CTA
    # instead of the playlist CTA. When the caller supplies that text, the
    # check validates it verbatim; the monolith default is unchanged.
    if closing_cta_text:
        normalised_script = " ".join(script.split())
        add(
            "script_ends_with_cta",
            normalised_script.endswith(str(closing_cta_text).strip()),
            "ends with the MM20 comment CTA: " + str(closing_cta_text)[:120],
        )
    else:
        add(
            "script_ends_with_cta",
            script_cta.ends_with_cta(script),
            script_cta.last_sentence(script)[:160] or "no closing sentence",
        )
    add(
        "captions_present",
        caption_events > 0,
        f"{caption_events} caption events",
    )
    add(
        "no_black_gap_over_0.5s",
        not blacks,
        "none" if not blacks else f"{len(blacks)} black stretch(es)",
    )
    if loudness["mean_db"] is not None:
        add(
            "audio_not_silent",
            loudness["mean_db"] > MIN_AUDIO_MEAN_DB,
            f"mean {loudness['mean_db']} dBFS",
        )
        add(
            "audio_not_clipping",
            loudness["peak_db"] is not None and loudness["peak_db"] <= MAX_AUDIO_PEAK_DB,
            f"peak {loudness['peak_db']} dBFS",
            critical=False,
        )
    # MM33 Bagian D: relative audio targets on the final mix. A miss
    # is a warning — the film is degraded, with the measured numbers
    # on the record — never a silent pass (the MM32 bed measured
    # -29.75 dB in voice-free windows while the report said "music:
    # bundled track").
    if loudness.get("music_ratio_db") is not None:
        ratio = loudness["music_ratio_db"]
        percent = 100.0 * (10.0 ** (ratio / 20.0))
        add(
            "music_bed_relative_level",
            abs(ratio - MUSIC_VO_RATIO_TARGET_DB) <= AUDIO_RATIO_TOLERANCE_DB,
            f"music bed is {percent:.0f}% of the VO level "
            f"({ratio:+.2f} dB; target 20%, "
            f"{MUSIC_VO_RATIO_TARGET_DB:+.2f} dB)",
            critical=False,
        )
    if loudness.get("sfx_ratio_db") is not None:
        ratio = loudness["sfx_ratio_db"]
        percent = 100.0 * (10.0 ** (ratio / 20.0))
        add(
            "sfx_accent_relative_level",
            abs(ratio - SFX_VO_RATIO_TARGET_DB) <= AUDIO_RATIO_TOLERANCE_DB,
            f"accent SFX peak is {percent:.0f}% of the VO level "
            f"({ratio:+.2f} dB; target 50% below VO, "
            f"{SFX_VO_RATIO_TARGET_DB:+.2f} dB)",
            critical=False,
        )
    # MM7: the scene count follows the story; it is only sanity-checked, never
    # required to hit a fixed quota.
    add(
        "scene_count_follows_story",
        4 <= scenes <= 12,
        f"{scenes} scenes (derived from the narration)",
        critical=False,
    )

    plan_scenes = list((plan or {}).get("scenes") or [])
    missing_media = [
        index for index, scene in enumerate(plan_scenes, 1)
        if not scene.get("code_visual")
        and (
            not scene.get("media_file")
            or not Path(str(scene.get("media_file"))).is_file()
        )
    ]
    add(
        "every_scene_has_a_visual_source",
        bool(plan_scenes) and not missing_media,
        "every scene has footage or a documented code visual" if not missing_media
        else f"missing for scenes {missing_media}",
    )

    # A footage scene with no verification record at all is unverified, not
    # silently verified: the record is written for every accepted clip, so a
    # missing one means the check never ran for that scene.
    unverified = [
        index for index, scene in enumerate(plan_scenes, 1)
        if scene.get("media_file") and not scene.get("code_visual")
        and (scene.get("visual_verification") or {}).get("status") != "approved"
    ]
    add(
        "footage_visually_verified",
        not unverified,
        "every accepted clip was approved by AI Vision" if not unverified
        else f"UNVERIFIED footage in scenes {unverified}",
        critical=False,
    )

    # Same rule for licences: a footage scene without a licence record has an
    # unconfirmed licence, not a confirmed one.
    unconfirmed_licence = [
        index for index, scene in enumerate(plan_scenes, 1)
        if scene.get("media_file") and not scene.get("code_visual")
        and (scene.get("license_info") or {}).get("status") != "confirmed"
    ]
    add(
        "footage_licences_confirmed",
        not unconfirmed_licence,
        "every clip has a traceable reusable licence" if not unconfirmed_licence
        else f"licence unconfirmed for scenes {unconfirmed_licence}",
        critical=False,
    )

    reused = [
        {"scene": index, "reused_from_scene": scene.get("reused_footage_from_scene")}
        for index, scene in enumerate((plan or {}).get("scenes", []), 1)
        if scene.get("reused_footage_from_scene") is not None
    ]
    add(
        "no_reused_footage_between_scenes",
        not reused,
        "none" if not reused else f"reused in {reused}",
        critical=False,
    )

    # An "approved" verdict without a numeric confidence is a verdict with no
    # recorded strength: the film may be fine, but the report cannot show how
    # strongly the verifier actually matched the footage to the narration.
    verified_confidences = [
        (scene.get("visual_verification") or {}).get("confidence")
        for scene in plan_scenes
        if scene.get("media_file") and not scene.get("code_visual")
        and (scene.get("visual_verification") or {}).get("status") == "approved"
    ]
    numeric_confidences = [
        float(value) for value in verified_confidences
        if isinstance(value, (int, float))
    ]
    add(
        "visual_verification_confidence_recorded",
        len(numeric_confidences) == len(verified_confidences),
        "confidence recorded for every approved scene"
        if len(numeric_confidences) == len(verified_confidences)
        else "{} of {} approved scene(s) carry no numeric confidence".format(
            len(verified_confidences) - len(numeric_confidences),
            len(verified_confidences)),
        critical=False,
    )

    # ---- Tahap 4: periodic frame review, container integrity, disclosure ----
    add(
        "no_black_or_empty_frames",
        not frame_review["dark_frames"],
        "every sampled frame has picture content"
        + (
            " ({} frame(s) inside the intentional fade bookends)".format(
                len(frame_review["bookend_frames"])
            )
            if frame_review["bookend_frames"] else ""
        )
        if not frame_review["dark_frames"]
        else "empty/black frames at {}".format(frame_review["dark_frames"][:6]),
    )
    add(
        "picture_changes_across_the_cut",
        frame_review["duplicate_ratio"] <= MAX_DUPLICATE_RATIO,
        "{:.0f}% of sampled frames repeat the previous one".format(
            frame_review["duplicate_ratio"] * 100.0),
        critical=False,
    )
    # MM17: repetition across the film, not just across one cut. Any warn
    # already forces quality_status to "degraded" below, which is the
    # intended floor for a film that shows the same picture twice.
    add(
        "no_repeated_picture_across_the_film",
        frame_review["nonadjacent_duplicate_ratio"] <= MAX_NONADJACENT_DUPLICATE_RATIO,
        "{:.0f}% of non-neighbouring sampled frame pairs are near-identical".format(
            frame_review["nonadjacent_duplicate_ratio"] * 100.0)
        if frame_review["nonadjacent_duplicate_ratio"] > MAX_NONADJACENT_DUPLICATE_RATIO
        else "no sampled picture repeats later in the film",
        critical=False,
    )
    low_light_ratio = len(frame_review["low_light_frames"]) / float(
        max(1, frame_review["samples"])
    )
    add(
        "frames_readable_on_phones",
        low_light_ratio <= 0.25,
        "{:.0f}% of sampled frames are dim (mean Y < {:.0f})".format(
            low_light_ratio * 100.0, MIN_VISIBLE_LUMA),
        critical=False,
    )
    aspect = str(container.get("sample_aspect_ratio") or "1:1")
    add(
        "pixel_aspect_ratio_square",
        aspect in ("1:1", "1/1", "0:1", "0/1", "N/A", "unknown"),
        "sample aspect ratio {}".format(aspect),
    )
    add(
        "codec_and_pixel_format_valid",
        container.get("video_codec") == "h264"
        and container.get("audio_codec") == "aac"
        and container.get("pix_fmt") == "yuv420p",
        "video {}, audio {}, pix_fmt {}".format(
            container.get("video_codec"), container.get("audio_codec"), container.get("pix_fmt")),
    )
    add(
        "video_decodes_without_errors",
        not decode_errors,
        "clean decode" if not decode_errors else "; ".join(decode_errors[:3])[:400],
    )
    if fps:
        add(
            "frame_rate_matches_configuration",
            abs(float(container.get("fps") or 0) - float(fps)) <= 0.5,
            "{} fps (configured {})".format(container.get("fps"), fps),
            critical=False,
        )
    audio_duration = container.get("audio_duration")
    video_duration = container.get("video_duration") or media["duration"]
    add(
        "audio_track_matches_video_length",
        audio_duration is not None and abs(float(audio_duration) - float(video_duration)) <= 0.6,
        "audio {}s vs video {}s".format(audio_duration, video_duration),
    )

    planned_gaps = []
    voice_events = [
        event for event in track_events(timeline, "voiceover")
        if event.get("end") is not None
    ]
    for previous, current in zip(voice_events, voice_events[1:]):
        gap_start = float(previous.get("end") or 0)
        gap_end = float(current.get("start") or 0)
        if gap_end - gap_start >= 0.4:
            planned_gaps.append((gap_start, gap_end))
    unplanned = []
    for window in silence_windows:
        if float(window.get("duration") or 0) < UNPLANNED_SILENCE_SECONDS:
            continue
        covered = any(
            min(float(window["end"]), gap_end) - max(float(window["start"]), gap_start) >= 0.5 * float(window["duration"])
            for gap_start, gap_end in planned_gaps
        )
        tail = float(window["start"]) >= float(media["duration"]) - 1.5
        if not covered and not tail:
            unplanned.append(window)
    add(
        "no_unplanned_audio_silence",
        not unplanned,
        "none" if not unplanned else "silent stretch(es) at {}".format(
            [item["start"] for item in unplanned][:6]),
        critical=False,
    )

    undocumented_visuals = []
    for index, scene in enumerate(plan_scenes, 1):
        if not scene.get("code_visual"):
            continue
        record = scene.get("code_visual_documentation") or {}
        missing = [
            key for key in (
                "visual_type", "purpose", "data_source", "rendering_params", "generator",
                "timing", "component_version", "illustrative",
            )
            if key not in record
        ]
        if missing or not record.get("disclosure"):
            undocumented_visuals.append({"scene": index, "missing": missing or ["disclosure"]})
        if scene.get("media_file"):
            undocumented_visuals.append({"scene": index, "missing": ["footage replaced by a code visual"]})
    add(
        "code_visuals_documented_and_disclosed",
        not undocumented_visuals,
        "no code visuals in this cut" if not undocumented_visuals and not any(
            scene.get("code_visual") for scene in plan_scenes
        ) else ("every generated visual is documented and labelled" if not undocumented_visuals
                else "undocumented: {}".format(undocumented_visuals[:4])),
    )

    timeline_problems = []
    if timeline:
        import timeline as timeline_module

        timeline_problems = timeline_module.validate_timeline(timeline)
        # MM15: an internally inconsistent timeline (scene gaps, a scene with
        # no visual source, voice-over running past the end) is a defect in
        # the delivered film, not a style note. It used to be a warning, so a
        # film whose own timeline did not line up still passed QC.
        add(
            "timeline_is_consistent",
            not timeline_problems,
            "all tracks line up" if not timeline_problems else "; ".join(timeline_problems[:4]),
        )
        add(
            "render_matches_timeline_duration",
            abs(float(media["duration"]) - float(timeline.get("duration") or 0)) <= 1.0,
            "render {:.2f}s vs timeline {:.2f}s".format(
                float(media["duration"]), float(timeline.get("duration") or 0)),
        )

    contact_sheet_path = None
    key_frame_sheet_path = None
    key_frame_times = []
    if build_sheets:
        contact_sheet_path = build_contact_sheet(
            final_path, Path(output_dir) / "qc_contact_sheet.jpg", media["duration"], sample_interval
        )
        key_frame_times = list(key_timestamps or []) or _default_key_timestamps(timeline, media["duration"])
        key_frame_sheet_path = build_key_frame_sheet(
            final_path, Path(output_dir) / "qc_key_frames.jpg", key_frame_times
        )
    add(
        "contact_sheet_review_available",
        bool(contact_sheet_path),
        "one frame every {:.1f}s".format(float(sample_interval))
        if contact_sheet_path else "contact sheet could not be built",
        critical=False,
    )

    frame_review["contact_sheet"] = str(contact_sheet_path) if contact_sheet_path else None
    frame_review["key_frame_sheet"] = str(key_frame_sheet_path) if key_frame_sheet_path else None
    frame_review["key_timestamps"] = key_frame_times
    frame_review["sample_interval"] = float(sample_interval)

    report = {
        "video": media,
        "voice_duration": round(float(voice_duration), 3),
        "audio": loudness,
        "black_frames": blacks,
        "caption_events": caption_events,
        "script_words": words,
        "scenes": scenes,
        "checks": checks,
        "container": container,
        "decode_errors": decode_errors,
        "silence_windows": silence_windows,
        "frame_review": frame_review,
        "timeline": {
            "duration": (timeline or {}).get("duration"),
            "scenes": len(((timeline or {}).get("tracks") or {}).get("video", {}).get("items") or []),
            "problems": timeline_problems,
        } if timeline else None,
        "qc_version": "tahap4",
        "status": "fail" if any(c["status"] == "fail" for c in checks) else "pass",
        # A film can pass every critical gate and still be a weak film:
        # unverified footage, unconfirmed licences or reused clips are
        # warnings, and a report that calls that outcome a plain "pass"
        # hides it. quality_status names it "degraded" instead, mirroring
        # the degraded-delivery language the pipeline already uses.
        "quality_status": (
            "fail" if any(c["status"] == "fail" for c in checks)
            else "degraded" if any(c["status"] == "warn" for c in checks)
            else "pass"
        ),
        "quality": {
            "warn_checks": [c["check"] for c in checks if c["status"] == "warn"],
            "unverified_scenes": unverified,
            "unconfirmed_licence_scenes": unconfirmed_licence,
            "reused_scenes": [item["scene"] for item in reused],
            "vision_confidence": {
                "verified_scenes": len(verified_confidences),
                "mean": (
                    round(sum(numeric_confidences) / len(numeric_confidences), 3)
                    if numeric_confidences else None
                ),
                "min": round(min(numeric_confidences), 3) if numeric_confidences else None,
            },
            "repetition": {
                "adjacent_duplicate_ratio": frame_review["duplicate_ratio"],
                "nonadjacent_duplicate_ratio": frame_review[
                    "nonadjacent_duplicate_ratio"
                ],
                "nonadjacent_duplicate_pairs": frame_review[
                    "nonadjacent_duplicate_pairs"
                ],
                "reused_scenes": [item["scene"] for item in reused],
            },
        },
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    failures = [c for c in checks if c["status"] == "fail"]
    if failures:
        raise RuntimeError(
            "Final quality control failed: "
            + "; ".join(f"{c['check']} ({c['detail']})" for c in failures)
        )
    return report


def write_qc_report(report, path="qc_report.json"):
    Path(path).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return Path(path)
