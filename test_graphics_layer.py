"""MM33 Bagian B tests: the designed graphics layer.

The spec builder is pure data (header segments, hook steps, pops,
credits window); the plate renderers are Pillow smoke-tested for
size/mode and for content staying inside the FB Reels safe zone.
The renderer route is flagged in graphics.py's module docstring:
rendered overlay plates via Pillow + FFmpeg, because the production
workflow provisions no Node/Chromium for HyperFrames.
"""

import tempfile
import unittest
from pathlib import Path

from PIL import Image

import graphics


def _plan():
    return {
        "title": "Nature's Silent Hijackers",
        "script": (
            "What if a fungus could drive an ant like a puppet? "
            "The fungus waits 1,500 years inside the forest. "
            "It commands 260 species worldwide today."
        ),
        "scenes": [
            {"mm20_sentence_numbers": [1], "credit": "Cam A · Pexels · CC0"},
            {"mm20_sentence_numbers": [2], "credit": "Cam B · Pexels · CC0"},
            {"mm20_sentence_numbers": [3], "credit": "Cam C · Pexels · CC0"},
        ],
        "mm20": {"sources": [
            {"name": "Britannica", "sentence_numbers": [1, 2]},
            {"name": "National Geographic", "sentence_numbers": [3]},
        ]},
        "fact_pops": [
            {"sentence": 2, "number": "1,500", "label": "years",
             "text": "1,500 years", "at": 12.0},
            {"sentence": 3, "number": "260", "label": "species worldwide",
             "text": "260 species worldwide", "at": 22.0},
        ],
    }


EVENTS = [
    {"start": 0.0, "end": 10.0},
    {"start": 10.0, "end": 20.0},
    {"start": 20.0, "end": 30.0},
]
SPANS = [(0.0, 10.0, 10.0), (10.0, 20.0, 10.0), (20.0, 30.0, 10.0)]


class SpecTests(unittest.TestCase):
    def setUp(self):
        self.spec = graphics.build_graphics_spec(_plan(), EVENTS, SPANS)

    def test_header_segments_carry_source_and_credit(self):
        header = self.spec["header"]
        self.assertEqual(len(header), 3)
        self.assertEqual(header[0]["source_label"], "Britannica")
        self.assertEqual(header[2]["source_label"], "National Geographic")
        self.assertIn("Cam A", header[0]["credit"])
        self.assertEqual(self.spec["brand"], "THE BIGGER PICTURE")

    def test_hook_builds_phrase_by_phrase(self):
        hook = self.spec["hook"]
        self.assertGreaterEqual(len(hook), 2)
        self.assertEqual(len(hook[-1]["phrases"]), len(hook))
        joined = " ".join(hook[-1]["phrases"])
        self.assertIn("puppet", joined)

    def test_year_pop_becomes_the_single_datacard(self):
        pops = self.spec["pops"]
        self.assertEqual(pops[0]["kind"], "datacard")  # 1,500 reads as a year
        self.assertEqual(pops[0]["value"], 1500)
        self.assertEqual(pops[1]["kind"], "counter")
        self.assertEqual(pops[1]["value"], 260)

    def test_second_year_stays_a_counter(self):
        plan = _plan()
        plan["fact_pops"] = [
            {"sentence": 2, "number": "1,500", "label": "years",
             "text": "1,500 years", "at": 12.0},
            {"sentence": 3, "number": "1,900", "label": "metres",
             "text": "1,900 metres", "at": 22.0},
        ]
        spec = graphics.build_graphics_spec(plan, EVENTS, SPANS)
        kinds = [pop["kind"] for pop in spec["pops"]]
        self.assertEqual(kinds, ["datacard", "counter"])

    def test_credits_window_is_the_closing_seconds(self):
        credits = self.spec["credits"]
        self.assertEqual(credits["end"], 30.0)
        self.assertLess(credits["start"], 30.0)
        self.assertGreater(credits["start"], 20.0)


class PlateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.spec = graphics.build_graphics_spec(_plan(), EVENTS, SPANS)

    def _assert_plate(self, path):
        image = Image.open(path)
        self.assertEqual(image.size, (1080, 1920))
        self.assertEqual(image.mode, "RGBA")
        return image

    def test_header_plate_content_stays_in_the_safe_zone(self):
        path = self.work / "header.png"
        graphics.render_header_plate(self.spec, self.spec["header"][0], path)
        image = self._assert_plate(path)
        bbox = image.getchannel("A").getbbox()
        self.assertIsNotNone(bbox)
        self.assertLess(bbox[3], graphics.SAFE_BOTTOM)

    def test_hook_plate_stays_above_the_caption_band(self):
        path = self.work / "hook.png"
        graphics.render_hook_plate(self.spec["hook"][-1], path)
        image = self._assert_plate(path)
        bbox = image.getchannel("A").getbbox()
        self.assertIsNotNone(bbox)
        self.assertLessEqual(bbox[3], graphics.HEADLINE_BAND_BOTTOM + 8)

    def test_counter_frames_count_up_and_hold(self):
        pop = self.spec["pops"][1]
        frames, hold = graphics.render_counter_frames(pop, self.work / "c")
        self.assertGreaterEqual(len(frames), 6)
        self._assert_plate(frames[0])
        self._assert_plate(hold)
        first = Image.open(frames[0]).getchannel("A").getbbox()
        last = Image.open(frames[-1]).getchannel("A").getbbox()
        self.assertIsNotNone(first)
        self.assertIsNotNone(last)

    def test_datacard_and_credits_plates_render(self):
        card = self.work / "card.png"
        graphics.render_datacard_plate(self.spec["pops"][0], card)
        self._assert_plate(card)
        credits = self.work / "credits.png"
        graphics.render_credits_plate(_plan(), self.spec, credits)
        image = self._assert_plate(credits)
        self.assertIsNotNone(image.getchannel("A").getbbox())

    def test_render_all_plates_counts_elements(self):
        plates, counts = graphics.render_all_plates(
            _plan(), self.spec, self.work / "plates"
        )
        self.assertEqual(counts["header"], 3)
        self.assertGreaterEqual(counts["hook_steps"], 2)
        self.assertEqual(counts["counters"], 1)
        self.assertEqual(counts["datacards"], 1)
        self.assertTrue(all(
            (plate.get("path") is None) or Path(plate["path"]).is_file()
            for plate in plates
        ))


if __name__ == "__main__":
    unittest.main()
