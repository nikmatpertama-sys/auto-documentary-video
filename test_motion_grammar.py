"""MM32 motion grammar + editorial slow-motion tests.

The user's complaint after MM30: "kebanyakan slide dari kiri ke
kanan" — nearly every whole-frame shot slid sideways because MM30
gave the cover path ONE horizontal pan. MM32 replaces the single pan
with a grammar:

- moves come from {push_in, pull_out, pan_left, pan_right, drift_up,
  drift_down, static}, assigned by shot function (hook pushes in,
  group openers pull out or drift, detail shots alternate small
  push-ins and static holds);
- HARD RULE: no move repeats on two adjacent shots, across group
  boundaries too; the plan records the move per shot and the summary
  reports move_variety + adjacent_move_repeats;
- slow motion is editorial: the hook shot plays 0.75x with optical
  flow (minterpolate, that shot only — it measured ~14x the plain
  chain's render cost), group openers 0.9x, everything else 1.0x, and
  the source range shrinks by the same factor so the timeline window
  stays exact.

The render tests use real ffmpeg renders and frame measurements —
string assertions alone cannot prove a push-in actually grows.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import editor

HAS_FFMPEG = shutil.which("ffmpeg") is not None
HAS_FFPROBE = shutil.which("ffprobe") is not None


def _landscape_probe(path):
    return {"width": 1920, "height": 1080, "duration": 60.0}


def _film_plan(scene_count=3):
    scenes = [
        {
            "narration": f"Sentence group {index}.",
            "media_file": f"clip{index}.mp4",
            "visual_type": "video",
        }
        for index in range(1, scene_count + 1)
    ]
    spans = [
        (float((index - 1) * 12), 12.0, 12.0)
        for index in range(1, scene_count + 1)
    ]
    return {"scenes": scenes}, spans


def _plan(scene_count=3):
    plan, spans = _film_plan(scene_count)
    return editor.plan_shots(
        plan, spans, probe=_landscape_probe,
        fps=30, width=1080, height=1920,
    )


class GrammarAssignmentTests(unittest.TestCase):
    def test_hook_shot_pushes_in(self):
        edit = _plan()
        self.assertEqual(edit["shots"][0]["motion"], "push_in")

    def test_no_adjacent_move_repeats_across_the_film(self):
        edit = _plan()
        moves = [shot["motion"] for shot in edit["shots"]]
        for first, second in zip(moves, moves[1:]):
            self.assertNotEqual(first, second, moves)
        self.assertEqual(edit["summary"]["adjacent_move_repeats"], 0)

    def test_move_variety_covers_at_least_three_moves(self):
        edit = _plan()
        self.assertGreaterEqual(edit["summary"]["move_variety"], 3)
        moves = {shot["motion"] for shot in edit["shots"]}
        self.assertTrue(moves <= set(editor.MOTIONS))

    def test_group_openers_open_the_frame_up(self):
        edit = _plan()
        openers = [
            shot for shot in edit["shots"] if shot["shot_in_scene"] == 1
        ]
        self.assertEqual(openers[0]["motion"], "push_in")  # the hook
        for opener in openers[1:]:
            self.assertIn(
                opener["motion"], ("pull_out", "drift_up", "drift_down")
            )

    def test_repair_pass_is_deterministic(self):
        shots = [{"motion": "pan_right"} for _ in range(4)]
        editor._repair_adjacent_moves(shots)
        moves = [shot["motion"] for shot in shots]
        for first, second in zip(moves, moves[1:]):
            self.assertNotEqual(first, second)
        again = [{"motion": "pan_right"} for _ in range(4)]
        editor._repair_adjacent_moves(again)
        self.assertEqual(moves, [shot["motion"] for shot in again])

    def test_stills_alternate_moves_too(self):
        plan = {"scenes": [
            {
                "narration": f"Still {index}.",
                "media_file": f"still{index}.jpg",
                "visual_type": "reference_image",
            }
            for index in range(1, 4)
        ]}
        spans = [(0.0, 10.0, 10.0), (10.0, 10.0, 10.0), (20.0, 10.0, 10.0)]
        edit = editor.plan_shots(
            plan, spans,
            probe=lambda path: {"width": 1600, "height": 1200},
            fps=30, width=1080, height=1920,
        )
        moves = [shot["motion"] for shot in edit["shots"]]
        self.assertTrue(moves)
        for first, second in zip(moves, moves[1:]):
            self.assertNotEqual(first, second, moves)


class EditorialSpeedTests(unittest.TestCase):
    def test_speed_grammar_per_shot_function(self):
        edit = _plan()
        by_position = {
            (shot["scene"], shot["shot_in_scene"]): shot
            for shot in edit["shots"]
        }
        hook = by_position[(1, 1)]
        self.assertEqual(hook["editorial_speed"], editor.HOOK_SHOT_SPEED)
        self.assertTrue(hook["optical_flow"])
        self.assertAlmostEqual(hook["speed"], editor.HOOK_SHOT_SPEED)
        opener = by_position[(2, 1)]
        self.assertEqual(opener["editorial_speed"], editor.GROUP_OPENER_SPEED)
        self.assertFalse(opener["optical_flow"])
        detail = by_position[(2, 2)]
        self.assertEqual(detail["editorial_speed"], 1.0)
        self.assertAlmostEqual(detail["speed"], 1.0)

    def test_source_range_shrinks_with_the_speed(self):
        edit = _plan()
        for shot in edit["shots"]:
            self.assertAlmostEqual(
                shot["source_end"] - shot["in_point"],
                shot["duration"] * shot["speed"],
                places=2,
            )

    def test_hook_graph_has_optical_flow_openers_do_not(self):
        edit = _plan()
        by_position = {
            (shot["scene"], shot["shot_in_scene"]): shot
            for shot in edit["shots"]
        }
        hook_graph = editor.footage_shot_filter(
            by_position[(1, 1)], width=1080, height=1920, fps=30
        )
        self.assertIn("minterpolate", hook_graph)
        self.assertIn("setpts=PTS/0.750000", hook_graph)
        opener_graph = editor.footage_shot_filter(
            by_position[(2, 1)], width=1080, height=1920, fps=30
        )
        self.assertIn("setpts=PTS/0.900000", opener_graph)
        self.assertNotIn("minterpolate", opener_graph)
        detail_graph = editor.footage_shot_filter(
            by_position[(2, 2)], width=1080, height=1920, fps=30
        )
        self.assertNotIn("minterpolate", detail_graph)


def _run(*args):
    subprocess.run(args, check=True, capture_output=True)


def _frame_mean(video, stamp, tmp):
    frame = Path(tmp) / f"mean_{stamp}.png"
    _run("ffmpeg", "-y", "-ss", str(stamp), "-i", str(video),
         "-frames:v", "1", str(frame))
    result = subprocess.run(
        ["ffmpeg", "-i", str(frame), "-vf",
         "scale=2:2,format=rgb24", "-f", "rawvideo", "-"],
        capture_output=True,
    )
    pixels = result.stdout
    return sum(pixels) / max(1, len(pixels))


def _centre_pixel(video, stamp, tmp):
    frame = Path(tmp) / f"centre_{stamp}.png"
    _run("ffmpeg", "-y", "-ss", str(stamp), "-i", str(video),
         "-frames:v", "1", str(frame))
    result = subprocess.run(
        ["ffmpeg", "-i", str(frame), "-vf",
         "crop=8:8:266:476,scale=1:1,format=rgb24",
         "-f", "rawvideo", "-"],
        capture_output=True,
    )
    return tuple(result.stdout[:3])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg required for render checks")
class RenderedMotionTests(unittest.TestCase):
    def _marked_source(self, tmp):
        # Black portrait frame with a white square at its centre: a
        # push-in must grow the square's share of the frame, a static
        # hold must not change it.
        clip = Path(tmp) / "marked.mp4"
        _run(
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "color=c=black:size=540x960:rate=30:duration=6",
            "-vf", "drawbox=x=160:y=370:w=220:h=220:color=white:t=fill",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip),
        )
        return clip

    def _render(self, clip, tmp, name, motion, duration=3.0):
        out = Path(tmp) / name
        editor.render_footage_shot(
            {"index": 1, "duration": duration, "source": str(clip),
             "in_point": 0.0, "source_seconds": duration, "speed": 1.0,
             "motion": motion, "punch_in": 1.0, "crop_bias": 0.5,
             "fill": editor.COVER_MODE},
            out, width=540, height=960, fps=30,
        )
        return out

    def test_push_in_grows_the_subject_static_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = self._marked_source(tmp)
            pushed = self._render(clip, tmp, "push.mp4", "push_in")
            held = self._render(clip, tmp, "held.mp4", "static")
            push_delta = (
                _frame_mean(pushed, 2.7, tmp) - _frame_mean(pushed, 0.2, tmp)
            )
            held_delta = abs(
                _frame_mean(held, 2.7, tmp) - _frame_mean(held, 0.2, tmp)
            )
            self.assertGreater(push_delta, 1.5)
            self.assertLess(held_delta, 1.0)

    def test_pan_moves_the_window_horizontally(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "halves.mp4"
            _run("ffmpeg", "-y",
                 "-f", "lavfi", "-i",
                 "color=c=red:size=480x540:rate=30:duration=6",
                 "-f", "lavfi", "-i",
                 "color=c=blue:size=480x540:rate=30:duration=6",
                 "-filter_complex", "[0][1]hstack",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip))
            out = Path(tmp) / "pan.mp4"
            editor.render_footage_shot(
                {"index": 1, "duration": 3.0, "source": str(clip),
                 "in_point": 0.0, "source_seconds": 3.0, "speed": 1.0,
                 "motion": "pan_right", "punch_in": 1.0, "crop_bias": 0.5,
                 "fill": editor.FIT_MODE},
                out, width=540, height=960, fps=30,
            )
            start = _centre_pixel(out, 0.2, tmp)
            end = _centre_pixel(out, 2.7, tmp)
            self.assertGreater(start[0], start[2])  # red side first
            self.assertGreater(end[2], end[0])      # blue side last


@unittest.skipUnless(HAS_FFMPEG and HAS_FFPROBE, "ffmpeg/ffprobe required")
class HookSlowMotionRenderTests(unittest.TestCase):
    def test_hook_shot_duration_stays_exact_with_optical_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "hero.mp4"
            _run(
                "ffmpeg", "-y", "-f", "lavfi",
                "-i", "testsrc2=size=270x480:rate=30:duration=5",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip),
            )
            out = Path(tmp) / "hook.mp4"
            editor.render_footage_shot(
                {"index": 1, "duration": 2.0, "source": str(clip),
                 "in_point": 0.0, "source_seconds": 1.5, "speed": 0.75,
                 "optical_flow": True, "motion": "push_in",
                 "punch_in": 1.0, "crop_bias": 0.5,
                 "fill": editor.COVER_MODE},
                out, width=270, height=480, fps=30,
            )
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "format=duration", "-of", "csv=p=0", str(out)],
                capture_output=True, text=True,
            )
            self.assertAlmostEqual(float(result.stdout.strip()), 2.0, delta=0.15)


if __name__ == "__main__":
    unittest.main()
