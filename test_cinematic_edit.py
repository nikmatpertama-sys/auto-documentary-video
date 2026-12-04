"""Tests for the MM11 edit engine and the narration de-duplication.

The renderer used to play one clip per scene and concatenate the files, which
shipped a slide show: a single static shot, mixed aspect ratios and a clip that
restarted from its first frame. These tests lock in the editing behaviour and
the guarantee that a sentence (above all the closing CTA) is spoken once.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import editor
import main
import script_cta

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _probe_stub(duration=10.0, width=1920, height=1080, window=None):
    def probe(path):
        return {
            "duration": duration,
            "width": width,
            "height": height,
            "aspect_ratio": width / float(max(1, height)),
            "window": window or (0.0, duration),
        }
    return probe


class ShotPlanTests(unittest.TestCase):
    def plan(self, scenes, spans, **kwargs):
        return editor.plan_shots(
            {"scenes": scenes}, spans, probe=_probe_stub(), fps=30,
            width=1080, height=1920, **kwargs
        )

    def test_a_long_scene_is_cut_into_several_shots(self):
        edit = self.plan(
            [{"media_file": "a.mp4", "narration": "one"}],
            [(0.0, 9.0, 9.0)],
        )
        self.assertGreaterEqual(len(edit["shots"]), 3)
        self.assertEqual(edit["summary"]["cuts"], len(edit["shots"]) - 1)

    def test_shots_start_at_different_points_of_the_clip(self):
        edit = self.plan(
            [{"media_file": "a.mp4", "narration": "one"}],
            [(0.0, 9.0, 9.0)],
        )
        starts = [shot["in_point"] for shot in edit["shots"]]
        self.assertEqual(len(starts), len(set(starts)))

    def test_neighbouring_shots_use_different_camera_moves(self):
        edit = self.plan(
            [{"media_file": "a.mp4", "narration": "one"}],
            [(0.0, 9.0, 9.0)],
        )
        moves = [shot["motion"] for shot in edit["shots"]]
        # MM32: the hard rule is ADJACENCY — the MM17 cycle's global
        # uniqueness is gone; a move may return after a different one
        # (push_in, static, push_in is a legal detail-shot rhythm).
        for first, second in zip(moves, moves[1:]):
            self.assertNotEqual(first, second, moves)

    def test_a_clip_shorter_than_its_shot_is_slowed_down_not_looped(self):
        # MM17: a moderately short clip is still slowed down instead of
        # looped, but only inside the allowed band (never below half speed).
        edit = editor.plan_shots(
            {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
            [(0.0, 8.0, 8.0)],
            probe=_probe_stub(duration=5.0, window=(0.0, 5.0)),
        )
        slowed = [shot for shot in edit["shots"] if shot["speed"] < 0.999]
        self.assertTrue(slowed)
        for shot in slowed:
            self.assertGreaterEqual(shot["speed"], editor.MIN_SHOT_SPEED)

    def test_a_clip_far_shorter_than_its_scene_is_rejected_not_stretched(self):
        # MM17: run #168 played a 7.66 s clip for 35.6 s of screen time. A
        # clip that cannot cover its scene at half speed or faster is
        # unusable for the scene, not smeared across it.
        with self.assertRaises(editor.ClipUnusableError):
            editor.plan_shots(
                {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
                [(0.0, 8.0, 8.0)],
                probe=_probe_stub(duration=1.2, window=(0.0, 1.2)),
            )

    def test_scene_durations_stay_on_the_narration_timeline(self):
        edit = self.plan(
            [{"media_file": "a.mp4", "narration": "one"},
             {"media_file": "b.mp4", "narration": "two"}],
            [(0.0, 6.0, 6.0), (6.0, 12.0, 6.0)],
            transition=0.3,
        )
        self.assertEqual(edit["scene_rows"][0]["start"], 0.0)
        self.assertEqual(edit["scene_rows"][1]["start"], 6.0)
        # The transition is added to the picture, never taken from narration.
        self.assertAlmostEqual(
            sum(editor.scene_visual_durations(edit)), 12.0 + 2 * 0.3, places=3
        )

    def test_a_reused_clip_starts_somewhere_else(self):
        edit = editor.plan_shots(
            {"scenes": [
                {"media_file": "a.mp4", "narration": "one"},
                {"media_file": "a.mp4", "narration": "two",
                 "reused_footage_from_scene": 1},
            ]},
            [(0.0, 6.0, 6.0), (6.0, 12.0, 6.0)],
            probe=_probe_stub(duration=20.0, window=(0.0, 20.0)),
        )
        first = [s["in_point"] for s in edit["shots"] if s["scene"] == 1]
        second = [s["in_point"] for s in edit["shots"] if s["scene"] == 2]
        self.assertFalse(set(first) & set(second))
        self.assertEqual(len(edit["summary"]["reused_sources"]), 1)

    def test_landscape_footage_fills_the_vertical_frame(self):
        edit = self.plan(
            [{"media_file": "wide.mp4", "narration": "one"}],
            [(0.0, 6.0, 6.0)],
        )
        for shot in edit["shots"]:
            self.assertEqual(shot["fill"], editor.COVER_MODE)
            graph = editor.footage_shot_filter(
                shot, width=1080, height=1920, fps=30
            )
            self.assertIn("zoompan", graph)
            self.assertNotIn("pad=", graph)

    def test_a_whole_frame_plan_pans_across_the_frame(self):
        # MM30 supersedes the blurred fill this test used to lock in:
        # the whole-frame shot is a full-bleed cover whose window pans
        # across the source width — no blur, no black bars, no plate.
        # MM32: moves are assigned by grammar (this shot is the hook
        # push-in); force the pan move to pin the pan graph shape.
        edit = self.plan(
            [{
                "media_file": "wide.mp4",
                "narration": "one",
                "smart_vertical_reframe": {
                    "mode": "whole_frame_fit_9x16",
                    "points": [{"x": 0.5, "t": 0.0}],
                },
            }],
            [(0.0, 6.0, 6.0)],
        )
        shot = edit["shots"][0]
        self.assertEqual(shot["fill"], editor.FIT_MODE)
        shot["motion"] = "pan_right"
        graph = editor.footage_shot_filter(shot, width=1080, height=1920, fps=30)
        self.assertNotIn("gblur", graph)
        self.assertNotIn("color=c=0x0B0B0D", graph)
        self.assertIn("min(1,n/", graph)

    def test_a_verified_crop_biases_the_cover_crop(self):
        edit = self.plan(
            [{
                "media_file": "wide.mp4",
                "narration": "one",
                "smart_vertical_reframe": {
                    "mode": "ai_content_aware_dynamic_crop",
                    "points": [{"x": 0.9, "t": 0.0}, {"x": 0.9, "t": 4.0}],
                },
            }],
            [(0.0, 6.0, 6.0)],
        )
        self.assertGreater(edit["shots"][0]["crop_bias"], 0.8)

    def test_a_still_scene_is_one_shot_with_a_blurred_fill(self):
        # MM26 supersedes the fill expectation: the probe stub reports a
        # LANDSCAPE still (1920x1080), which now fills the frame with the
        # full-bleed cover crop instead of the blurred fit (the user's
        # "no cheap letterbox" rule). MM30 extends the cover to stills
        # of every orientation — see test_no_blur_fill.
        edit = self.plan(
            [{"media_file": "map.jpg", "visual_type": "reference_image",
              "narration": "one"}],
            [(0.0, 6.0, 6.0)],
        )
        self.assertEqual(len(edit["shots"]), 1)
        self.assertEqual(edit["shots"][0]["kind"], "reference_image")
        self.assertEqual(edit["shots"][0]["fill"], editor.COVER_MODE)


class NarrationRepeatTests(unittest.TestCase):
    def test_the_cta_is_only_appended_once(self):
        narrations = ["Ants live in colonies.", "They farm fungus."]
        first, info = script_cta.enforce_cta(narrations, "en", topic="Ants")
        self.assertEqual(info["source"], "appended")
        second, info = script_cta.enforce_cta(first, "en", topic="Ants")
        self.assertEqual(script_cta.playlist_cta_count(second[-1]), 1)
        self.assertEqual(len(script_cta.repeated_sentences(second)), 0)

    def test_a_repeated_closing_line_is_removed(self):
        cta = script_cta.build_cta("en", topic="Ants")
        narrations = ["Ants live in colonies.", f"They farm fungus. {cta} {cta}"]
        cleaned, info = script_cta.enforce_cta(narrations, "en", topic="Ants")
        self.assertEqual(script_cta.playlist_cta_count(cleaned[-1]), 1)
        self.assertTrue(info["removed_duplicate_sentences"])

    def test_a_repeated_sentence_is_reported(self):
        repeated = script_cta.repeated_sentences([
            "The queen lays the eggs.",
            "The workers feed the larvae.",
            "The queen lays the eggs.",
        ])
        self.assertEqual(len(repeated), 1)

    def test_a_repeated_line_in_the_voiceover_is_rejected(self):
        cta = script_cta.build_cta("en", topic="Ants")
        plan = {
            "script": f"Ants farm fungus. Ants farm fungus. {cta}",
            "cta": {"text": cta},
        }
        events = [
            {"start": 0.0, "end": 2.0, "text": "Ants farm fungus."},
            {"start": 2.0, "end": 4.0, "text": "Ants farm fungus."},
            {"start": 4.0, "end": 7.0, "text": cta},
        ]
        with self.assertRaisesRegex(RuntimeError, "repeats"):
            main.verify_cta_in_voiceover(plan, events, 7.0)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg is required for the edit render test")
class EditRenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make_clip(self, name, size, seconds=4):
        path = self.root / name
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
             "-i", f"testsrc2=s={size}:r=30:d={seconds}",
             "-pix_fmt", "yuv420p", str(path)],
            check=True,
        )
        return str(path)

    def test_a_landscape_and_a_portrait_clip_assemble_into_one_vertical_film(self):
        wide = self.make_clip("wide.mp4", "1280x720")
        tall = self.make_clip("tall.mp4", "720x1280")
        scenes = [
            {"media_file": wide, "narration": "one"},
            {"media_file": tall, "narration": "two"},
        ]
        spans = [(0.0, 4.0, 4.0), (4.0, 8.0, 4.0)]
        edit = editor.plan_shots(
            {"scenes": scenes}, spans, probe=main.edit_probe,
            fps=30, width=270, height=480,
        )
        segment_files = []
        for row in edit["scene_rows"]:
            shot_files = []
            for shot in edit["shots"]:
                if shot["scene"] != row["scene"]:
                    continue
                out = self.root / f"shot_{shot['index']:02d}.mp4"
                editor.render_footage_shot(
                    shot, out, width=270, height=480, fps=30, crf="28"
                )
                shot_files.append(out)
            segment = self.root / f"segment_{row['scene']}.mp4"
            editor.concat_clips(
                shot_files, segment, width=270, height=480, fps=30
            )
            segment_files.append(segment)

        master = self.root / "base.mp4"
        editor.assemble_film(
            segment_files, editor.scene_visual_durations(edit), master,
            total_duration=8.0, fps=30, crf="28",
        )
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=width,height", "-of", "json", str(master)],
            capture_output=True, text=True, check=True,
        )
        info = json.loads(probe.stdout)
        duration = float(info["format"]["duration"])
        stream = info["streams"][0]
        self.assertAlmostEqual(duration, 8.0, delta=0.15)
        self.assertEqual((stream["width"], stream["height"]), (270, 480))


if __name__ == "__main__":
    unittest.main()
