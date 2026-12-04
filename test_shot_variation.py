"""Shot variation tests (visual audit distillation).

A still held on screen for ten seconds with a single slow push-in was
one of the visible "editing is trash" defects: the MM19 rule only split
stills longer than 10s, and only at sentence boundaries. The plan now
guarantees no still shot holds longer than 6s, and split shots differ
in motion and punch. Long footage groups keep their ~4s cut rhythm.
"""

import unittest

import editor


def _probe_stub(duration=30.0, width=1920, height=1080):
    def probe(path):
        return {
            "duration": duration,
            "width": width,
            "height": height,
            "aspect_ratio": width / float(max(1, height)),
            "window": (0.0, duration),
        }

    return probe


def _plan(scenes, spans, **kwargs):
    return editor.plan_shots(
        {"scenes": scenes}, spans, probe=_probe_stub(), fps=30,
        width=1080, height=1920, **kwargs
    )


class StillSplitTests(unittest.TestCase):
    def test_a_ten_second_still_is_split(self):
        edit = _plan(
            [{
                "media_file": "still.jpg", "narration": "one",
                "visual_type": "reference_image",
            }],
            [(0.0, 10.0, 10.0)],
            shot_seconds=4.0,
        )
        shots = edit["shots"]
        self.assertGreaterEqual(len(shots), 2)
        for shot in shots:
            self.assertEqual(shot["kind"], "reference_image")
            self.assertLessEqual(shot["duration"], 6.5, shot)
        # The split is a visible change: motions and punches differ.
        self.assertGreater(len({shot["motion"] for shot in shots}), 1)
        self.assertGreater(len({shot["punch_in"] for shot in shots}), 1)

    def test_no_still_shot_holds_longer_than_six_seconds(self):
        edit = _plan(
            [{
                "media_file": "still.jpg", "narration": "one",
                "visual_type": "reference_image",
            }],
            [(0.0, 17.0, 17.0)],
            shot_seconds=4.0,
        )
        self.assertGreaterEqual(len(edit["shots"]), 3)
        for shot in edit["shots"]:
            self.assertLessEqual(shot["duration"], editor.STILL_MAX_SHOT_SECONDS + 0.5)

    def test_a_short_still_stays_one_shot(self):
        edit = _plan(
            [{
                "media_file": "still.jpg", "narration": "one",
                "visual_type": "reference_image",
            }],
            [(0.0, 5.0, 5.0)],
            shot_seconds=4.0,
        )
        self.assertEqual(len(edit["shots"]), 1)


class FootageRhythmTests(unittest.TestCase):
    def test_a_long_footage_group_cuts_every_four_to_five_seconds(self):
        edit = _plan(
            [{"media_file": "clip.mp4", "narration": "one"}],
            [(0.0, 21.0, 21.0)],
            shot_seconds=4.0,
        )
        shots = edit["shots"]
        self.assertGreaterEqual(len(shots), 4)
        for shot in shots:
            self.assertLessEqual(shot["duration"], 5.5, shot)


if __name__ == "__main__":
    unittest.main()
