"""MM25 regression tests: documentary pacing + the cinematic grade finish.

The reference takes run long and calm (ATM analysis); the monolith's
2.4s shot rhythm made the Fase B film feel like a fast-cut slideshow.
MM25 lets the caller pass a shot rhythm through main.render into the
edit engine (Fase B passes 4.0s) and adds the gentle vignette named in
the installed ultimate-video-editing compositing recipes to the single
shared grade.
"""

import unittest
from unittest import mock

import editor
import main
import mm20_produce as produce


class GradeTests(unittest.TestCase):
    def test_grade_keeps_mm18_shadow_floor_and_adds_vignette(self):
        # MM31: the floor now lives inside the combined floor+shoulder
        # expression; the invariant that matters is unchanged - no graded
        # pixel may fall below luma 44, and highlights are shouldered.
        self.assertIn(",44)", editor.GRADE_FILTER)
        self.assertIn("200+(val-200)*0.55", editor.GRADE_FILTER)
        self.assertEqual(editor.GRADE_LOOK["shadow_floor"], 44)
        self.assertIn("vignette=angle=PI/5", editor.GRADE_FILTER)
        # The vignette must run after the luma floor, never before it.
        self.assertLess(
            editor.GRADE_FILTER.index("lutyuv"),
            editor.GRADE_FILTER.index("vignette"),
        )


class ShotRhythmTests(unittest.TestCase):
    def test_faseb_rhythm_is_documentary_pacing(self):
        self.assertEqual(produce.MM20_SHOT_SECONDS, 4.0)
        self.assertGreater(produce.MM20_SHOT_SECONDS, main.EDIT_SHOT_SECONDS)

    def test_render_threads_shot_seconds_into_the_edit_plan(self):
        captured = {}

        def fake_plan_shots(plan, spans, **kwargs):
            captured.update(kwargs)
            return {
                "summary": {"shots": 0, "scenes": 0, "cuts": 0,
                            "crossfades": 0, "slow_motion_shots": 0,
                            "fit_fill_shots": 0},
                "scene_rows": [],
                "shots": [],
            }

        plan = {"scenes": []}
        spans = []
        with mock.patch.object(editor, "plan_shots", fake_plan_shots), \
                mock.patch.object(editor, "write_edit_plan", lambda *a: None), \
                mock.patch.object(main, "_assert_no_black_gap", lambda *a: None):
            with self.assertRaises(Exception):
                # No scenes: assembly must fail later; the planning call
                # is what this test observes.
                main.render_cinematic_edit(plan, spans, 10.0, shot_seconds=4.0)
        self.assertEqual(captured.get("shot_seconds"), 4.0)

    def test_render_default_keeps_monolith_rhythm(self):
        captured = {}

        def fake_plan_shots(plan, spans, **kwargs):
            captured.update(kwargs)
            return {
                "summary": {"shots": 0, "scenes": 0, "cuts": 0,
                            "crossfades": 0, "slow_motion_shots": 0,
                            "fit_fill_shots": 0},
                "scene_rows": [],
                "shots": [],
            }

        with mock.patch.object(editor, "plan_shots", fake_plan_shots), \
                mock.patch.object(editor, "write_edit_plan", lambda *a: None), \
                mock.patch.object(main, "_assert_no_black_gap", lambda *a: None):
            with self.assertRaises(Exception):
                main.render_cinematic_edit({"scenes": []}, [], 10.0)
        self.assertEqual(captured.get("shot_seconds"), main.EDIT_SHOT_SECONDS)


if __name__ == "__main__":
    unittest.main()
