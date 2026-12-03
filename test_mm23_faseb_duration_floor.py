"""MM23 regression tests: Fase B must not inherit the monolith's 70s floor.

Production evidence (run 47184032256, 2026-12-04): the operator-approved
122-word jellyfish script produced a 52.03s VO timeline; VO and per-sentence
footage stages completed, then main.render refused with "Refusing to render
a video shorter than 70s." The 70s floor is a monolith format rule (the
orchestrator grows scripts to reach it); in Fase B the human checkpoint
replaces it — the operator approved the script's length by approving the
script. Fase B therefore passes its own stub-guard floor to render, while
the monolith default stays exactly 70s.
"""

import unittest
from unittest import mock

import main
import mm20_produce as produce


class RenderFloorTests(unittest.TestCase):
    def test_monolith_default_still_refuses_short_video(self):
        with self.assertRaises(RuntimeError) as caught:
            main.render({}, [], 52.0)
        self.assertIn("shorter than 70s", str(caught.exception))

    def test_explicit_floor_lets_52s_timeline_past_the_guard(self):
        # scene_durations is the first work after the entry guard; a
        # sentinel raised there proves the guard let the call through.
        sentinel = RuntimeError("sentinel: past the duration guard")
        with mock.patch.object(main, "scene_durations", side_effect=sentinel):
            with self.assertRaises(RuntimeError) as caught:
                main.render({}, [], 52.0,
                            min_duration=produce.MM20_MIN_VIDEO_DURATION)
        self.assertEqual(str(caught.exception), str(sentinel))

    def test_explicit_floor_still_refuses_stub(self):
        with self.assertRaises(RuntimeError) as caught:
            main.render({}, [], 3.0,
                        min_duration=produce.MM20_MIN_VIDEO_DURATION)
        self.assertIn("shorter than 20s", str(caught.exception))

    def test_faseb_floor_is_below_monolith_floor(self):
        self.assertEqual(main.MIN_VIDEO_DURATION, 70.0)
        self.assertLess(produce.MM20_MIN_VIDEO_DURATION,
                        main.MIN_VIDEO_DURATION)
        self.assertGreater(produce.MM20_MIN_VIDEO_DURATION, 0.0)


if __name__ == "__main__":
    unittest.main()
