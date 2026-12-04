"""Tests for the MM17 editing fixes: black frames, repetition, real editing.

Run #168 was the evidence for all three defects:

* scene 5's clip was bright at the edges and black in the middle, the vision
  verifier excused a near-black sample frame, and QC only caught the black
  stretch after a 43-minute render;
* a 7.66 s clip supplied 35.6 s of screen time (scene 4 + scene 6), shot
  ranges overlapped heavily, reused clips were retried under new queries
  until one passed, and QC never compared non-neighbouring frames;
* cuts fell mid-sentence, "shot size" varied by 6%, and in-scene cuts had
  no sound-design marker.
"""

import io as io_module
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import editor
import main
import qc
import reference_style

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _probe_stub(duration=20.0, window=None, segments=None):
    def probe(path):
        info = {
            "duration": duration,
            "width": 1920,
            "height": 1080,
            "aspect_ratio": 1920 / 1080.0,
            "window": window or (0.0, duration),
        }
        if segments is not None:
            info["segments"] = segments
        return info
    return probe


def _ranges_overlap(first, second):
    return first[0] < second[1] and second[0] < first[1]


class BlackSegmentPlacementTests(unittest.TestCase):
    def test_shots_avoid_a_black_stretch_in_the_middle_of_a_clip(self):
        # Segments describe a 30 s clip that is black from 10 s to 20 s.
        edit = editor.plan_shots(
            {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
            [(0.0, 12.0, 12.0)],
            probe=_probe_stub(duration=30.0, segments=[(0.0, 10.0), (20.0, 30.0)]),
        )
        self.assertGreaterEqual(len(edit["shots"]), 3)
        for shot in edit["shots"]:
            shot_range = (shot["in_point"], shot["source_end"])
            self.assertFalse(
                _ranges_overlap(shot_range, (10.0, 20.0)),
                f"shot {shot['index']} sits in the black stretch: {shot_range}",
            )

    def test_a_clip_without_enough_black_free_material_is_unusable(self):
        with self.assertRaises(editor.ClipUnusableError):
            editor.plan_shots(
                {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
                [(0.0, 12.0, 12.0)],
                probe=_probe_stub(duration=30.0, segments=[(0.0, 3.0)]),
            )


class NonOverlappingShotTests(unittest.TestCase):
    def test_shot_ranges_never_overlap_within_or_across_scenes(self):
        # The run #168 pattern: one clip covering its own scene and standing
        # in for a second one. Every range of the shared source must differ.
        edit = editor.plan_shots(
            {"scenes": [
                {"media_file": "a.mp4", "narration": "one"},
                {"media_file": "b.mp4", "narration": "two"},
                {"media_file": "a.mp4", "narration": "three",
                 "reused_footage_from_scene": 1},
            ]},
            [(0.0, 9.0, 9.0), (9.0, 18.0, 9.0), (18.0, 27.0, 9.0)],
            probe=_probe_stub(duration=30.0),
        )
        by_source = {}
        for shot in edit["shots"]:
            by_source.setdefault(shot["source"], []).append(
                (shot["in_point"], shot["source_end"])
            )
        for source, ranges in by_source.items():
            for index, first in enumerate(ranges):
                for second in ranges[index + 1:]:
                    self.assertFalse(
                        _ranges_overlap(first, second),
                        f"{source}: ranges {first} and {second} overlap",
                    )

    def test_in_points_of_one_source_stay_apart(self):
        edit = editor.plan_shots(
            {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
            [(0.0, 6.0, 6.0)],
            probe=_probe_stub(duration=20.0),
        )
        points = [shot["in_point"] for shot in edit["shots"]]
        for index, first in enumerate(points):
            for second in points[index + 1:]:
                self.assertGreaterEqual(abs(first - second), 1.5)

    def test_a_short_clip_is_not_stretched_across_a_long_scene(self):
        # Run #168, scene 6: a 7.66 s clip covered a 23.29 s scene.
        with self.assertRaises(editor.ClipUnusableError):
            editor.plan_shots(
                {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
                [(0.0, 23.29, 23.29)],
                probe=_probe_stub(duration=7.66),
                max_shots=6,
            )

    def test_moderate_slowdown_stays_inside_the_allowed_band(self):
        edit = editor.plan_shots(
            {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
            [(0.0, 9.0, 9.0)],
            probe=_probe_stub(duration=6.0),
        )
        for shot in edit["shots"]:
            self.assertGreaterEqual(shot["speed"], editor.MIN_SHOT_SPEED)
            self.assertLessEqual(shot["speed"], 1.0)


class ShotVariationTests(unittest.TestCase):
    def test_shot_sizes_follow_the_ladder(self):
        edit = editor.plan_shots(
            {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
            [(0.0, 9.0, 9.0)],
            probe=_probe_stub(duration=20.0),
        )
        punches = [shot["punch_in"] for shot in edit["shots"]]
        self.assertEqual(
            punches, list(editor.SHOT_SIZE_LADDER[:len(punches)])
        )
        self.assertGreater(max(punches), 1.3)

    def test_motion_sequence_rotates_between_scenes(self):
        scenes = [
            {"media_file": "a.mp4", "narration": "one"},
            {"media_file": "b.mp4", "narration": "two"},
        ]
        spans = [(0.0, 9.0, 9.0), (9.0, 18.0, 9.0)]
        edit = editor.plan_shots(
            {"scenes": scenes}, spans, probe=_probe_stub(duration=20.0)
        )
        first = [s["motion"] for s in edit["shots"] if s["scene"] == 1]
        second = [s["motion"] for s in edit["shots"] if s["scene"] == 2]
        self.assertEqual(len(first), len(second))
        self.assertNotEqual(first, second)

    def test_cutaway_shots_alternate_between_two_sources(self):
        def probe(path):
            return {
                "duration": 20.0,
                "width": 1920,
                "height": 1080,
                "aspect_ratio": 1920 / 1080.0,
                "window": (0.0, 20.0),
            }

        edit = editor.plan_shots(
            {"scenes": [{
                "media_file": "a.mp4",
                "cutaway_file": "b.mp4",
                "narration": "one",
            }]},
            [(0.0, 9.0, 9.0)],
            probe=probe,
        )
        sources = [shot["source"] for shot in edit["shots"]]
        self.assertEqual(sources[0], "a.mp4")
        self.assertEqual(sources[1], "b.mp4")
        self.assertEqual(sources[2], "a.mp4")
        self.assertEqual(edit["summary"]["cutaway_scenes"], 1)


class SentenceSnapTests(unittest.TestCase):
    def test_cuts_snap_to_sentence_boundaries(self):
        edit = editor.plan_shots(
            {"scenes": [{"media_file": "a.mp4", "narration": "one"}]},
            [(0.0, 7.2, 7.2)],
            probe=_probe_stub(duration=20.0),
            sentence_bounds={1: [2.4, 4.8]},
        )
        durations = [shot["duration"] for shot in edit["shots"]]
        self.assertEqual(len(durations), 3)
        self.assertAlmostEqual(durations[0], 2.4, places=2)
        self.assertAlmostEqual(durations[1], 2.4, places=2)
        for duration in durations:
            self.assertGreaterEqual(duration, editor.MIN_SHOT_SECONDS)


class ReuseGateTests(unittest.TestCase):
    def asset(self, duration=12.0):
        return {
            "scene": 1,
            "path": "scene_01.mp4",
            "hit": {"source": "Coverr", "id": "abc", "duration": duration},
        }

    def test_a_clip_shorter_than_the_receiving_scene_is_not_reused(self):
        # Run #168: the 7.66 s clip was reused for the 23.29 s scene 6.
        self.assertFalse(main.footage_reuse_allowed(
            self.asset(duration=7.66), {}, scene_seconds=23.29
        ))
        self.assertTrue(main.footage_reuse_allowed(
            self.asset(duration=25.0), {}, scene_seconds=23.29
        ))

    def test_at_most_one_scene_per_film_may_be_reused_footage(self):
        self.assertTrue(main.footage_reuse_allowed(
            self.asset(), {}, film_reused_scenes=0
        ))
        self.assertFalse(main.footage_reuse_allowed(
            self.asset(), {}, film_reused_scenes=1
        ))

    def test_estimate_scene_seconds_uses_the_narration(self):
        scene = {"narration": " ".join(["word"] * 25)}
        self.assertAlmostEqual(main.estimate_scene_seconds(scene), 10.0)


class VisionLumaGateTests(unittest.TestCase):
    def _jpeg(self, value):
        from PIL import Image

        buffer = io_module.BytesIO()
        Image.new("RGB", (64, 64), (value, value, value)).save(
            buffer, format="JPEG"
        )
        return buffer.getvalue()

    def test_frame_mean_luma_distinguishes_black_from_bright(self):
        self.assertLess(main.frame_mean_luma(self._jpeg(4)), 20.0)
        self.assertGreater(main.frame_mean_luma(self._jpeg(210)), 200.0)
        self.assertIsNone(main.frame_mean_luma(b"not an image"))

    def test_a_near_black_sample_frame_rejects_without_a_provider(self):
        frames = [self._jpeg(210), self._jpeg(4), self._jpeg(180)]
        relevant, confidence, reason, provider = main.verify_footage_visually(
            "unused.mp4",
            {"visual_query": "tower", "narration": "The tower."},
            "tower",
            frames_override=frames,
        )
        self.assertFalse(relevant)
        self.assertEqual(confidence, 0.0)
        self.assertIn("near_black_frame", reason)
        self.assertEqual(provider, "Local luma gate")


class QcRepetitionTests(unittest.TestCase):
    def test_nonadjacent_repeats_are_measured(self):
        bright_a = bytes([120] * 64)
        bright_b = bytes([30] * 64)
        samples = [
            {"time": 0.0, "mean": 120.0, "signature": bright_a},
            {"time": 1.5, "mean": 30.0, "signature": bright_b},
            {"time": 3.0, "mean": 120.0, "signature": bright_a},
            {"time": 30.0, "mean": 120.0, "signature": bright_a},
        ]
        review = qc.analyze_frame_samples(samples, duration=40.0)
        self.assertGreater(review["nonadjacent_duplicate_ratio"], 0.0)
        self.assertIn([0.0, 30.0], review["nonadjacent_duplicate_pairs"])

    def test_distinct_frames_have_no_nonadjacent_repeats(self):
        samples = [
            {"time": index * 1.5, "mean": 100.0,
             "signature": bytes([index * 40] * 64)}
            for index in range(5)
        ]
        review = qc.analyze_frame_samples(samples, duration=40.0)
        self.assertEqual(review["nonadjacent_duplicate_ratio"], 0.0)


class SfxTierTests(unittest.TestCase):
    # MM31 replaced the MM17 tier grammar this class originally pinned:
    # whooshes now mark scene transitions ONLY (in-scene cuts are silent),
    # and the stem also carries a hook riser, chapter sub hits and a
    # closing sting. The event-grammar assertions live in
    # test_audio_post.py; this test keeps the mix-graph level check.
    def test_whoosh_marks_scene_transitions_only(self):
        commands = []

        def fake_run(command):
            commands.append(command)

        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(main, "OUT", Path(temp_dir)), \
                mock.patch.object(main, "SFX_ENABLED", True), \
                mock.patch.object(
                    reference_style, "music_bed_available", return_value=True
                ), \
                mock.patch.object(
                    reference_style, "build_whoosh",
                    side_effect=lambda path, run_command=None: Path(path),
                ), \
                mock.patch.object(
                    reference_style, "build_impact",
                    side_effect=lambda path, run_command=None: Path(path),
                ), \
                mock.patch.object(main, "run", side_effect=fake_run):
            result = main.build_sfx_track(
                20.0, [0.0, 10.0], shot_starts=[0.0, 5.0, 10.0, 15.0]
            )
        self.assertIsNotNone(result)
        graph = next(
            part for command in commands for part in command
            if "adelay" in part
        )
        # The scene cut at 10 s carries the whoosh; the in-scene cuts at
        # 5 s and 15 s are silent now. The riser leans into the hook
        # impact at 50 ms, attenuated by its relative gain.
        self.assertIn("adelay=10000|10000", graph)
        self.assertNotIn("adelay=5000|5000", graph)
        self.assertNotIn("adelay=15000|15000", graph)
        self.assertIn("adelay=50|50", graph)
        self.assertIn("volume=-4.0dB", graph)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg is required for the synthetic-video tests")
class SyntheticVideoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # 6 s bright, 3 s black, 6 s bright: the run #168 scene 5 shape.
        self.video = self.root / "midblack.mp4"
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "color=c=white:s=320x240:r=10:d=6",
                "-f", "lavfi", "-i", "color=c=black:s=320x240:r=10:d=3",
                "-f", "lavfi", "-i", "color=c=white:s=320x240:r=10:d=6",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[out]",
                "-map", "[out]", "-pix_fmt", "yuv420p", str(self.video),
            ],
            check=True,
        )

    def test_black_free_segments_exclude_the_middle(self):
        segments = main.footage_black_free_segments(str(self.video), 15.0)
        self.assertEqual(len(segments), 2)
        self.assertLessEqual(segments[0][1], 6.1)
        self.assertGreaterEqual(segments[1][0], 8.9)

    def test_edit_probe_segments_and_plan_avoid_the_black_stretch(self):
        info = main.edit_probe(str(self.video))
        self.assertIn("segments", info)
        edit = editor.plan_shots(
            {"scenes": [{"media_file": str(self.video), "narration": "one"}]},
            [(0.0, 9.0, 9.0)],
            probe=main.edit_probe,
            fps=30, width=270, height=480,
        )
        for shot in edit["shots"]:
            self.assertFalse(
                _ranges_overlap(
                    (shot["in_point"], shot["source_end"]), (6.0, 9.0)
                ),
                f"shot placed in the black stretch: {shot}",
            )

    def test_fail_fast_blackdetect_names_the_segment(self):
        with self.assertRaisesRegex(RuntimeError, "black stretch"):
            main._assert_no_black_gap(str(self.video), "Scene 5 edit segment")


if __name__ == "__main__":
    unittest.main()
