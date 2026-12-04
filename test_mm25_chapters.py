"""MM25 regression tests: ATM chapter grammar + auto micro-chapters.

The reference analysis (analisis-referensi-alam-semenit.md) prescribes
chapter titles as overlays ON the footage — a thin label over a bold
title — but MM20 only rendered a single all-caps line, and only when the
operator hand-wrote chapters.json. MM25 renders the two-part form and
derives micro-chapters from the script structure when none are supplied.
"""

import tempfile
import unittest
from pathlib import Path

import mm20_produce as produce
import mm20_script

CTA = mm20_script.COMMENT_CTA

BODY = [
    "What if a giant jellyfish could drift through the deep sea?",
    "Its bell pulses slowly above the dark water.",
    "Long tentacles trail behind it like ribbons.",
    "The lion's mane jellyfish grows longer than a whale.",
    "Its sting can burn skin through a wetsuit.",
    "Nomura's jellyfish blooms clog fishing nets every summer.",
    "Currents carry the giants across whole oceans.",
    "They have no brain and no heart at all.",
    "Yet they have survived five hundred million years.",
    "Predators still hunt them in the open sea.",
    "Turtles follow the blooms for an easy meal.",
]
SCRIPT = " ".join(BODY) + " " + CTA
SENTENCES = mm20_script.split_script_sentences(SCRIPT)

VISUALS = [
    "hook visual",
    "Underwater shot of a giant jellyfish bell pulsing",
    "Close-up of long tentacles trailing in current",
    "Wide shot of a lion's mane jellyfish beside a whale",
    "Macro shot of stinging tentacles and skin",
    "Fishing boats hauling nets full of jellyfish",
    "Aerial view of ocean currents and drifting blooms",
    "Anatomy diagram of a jellyfish without a brain",
    "Fossil layers showing ancient jellyfish impressions",
    "A shark hunting through a jellyfish bloom",
    "Sea turtles feeding among drifting jellyfish",
    "calm sea surface at dawn",
    "calm sea surface at dawn",
]


def package_for(sentences):
    return {
        "title": "Giants of the Deep",
        "mood": "wondrous",
        "sentences": [
            {
                "number": index,
                "text": sentence,
                "source_name": "Example",
                "source_url": "https://example.org",
                "visual": VISUALS[index - 1],
                "share_with_previous": False,
            }
            for index, sentence in enumerate(sentences, 1)
        ],
        "fact_check": {"status": "pass"},
    }


class AutoChapterTests(unittest.TestCase):
    def test_chapterable_script_gets_auto_chapters(self):
        plan = produce.build_plan(SCRIPT, package=package_for(SENTENCES))
        chapters = plan["chapters"]
        self.assertEqual(plan["mm20"]["chapters_source"], "auto")
        self.assertGreaterEqual(len(chapters), 3)
        self.assertLessEqual(len(chapters), 5)
        # Chapters never start on the hook sentence.
        self.assertTrue(all(ch["sentence"] >= 2 for ch in chapters))
        starts = [ch["sentence"] for ch in chapters]
        self.assertEqual(starts, sorted(set(starts)))
        for chapter in chapters:
            self.assertTrue(chapter["title"].strip())

    def test_auto_title_comes_from_the_visual_plan(self):
        plan = produce.build_plan(SCRIPT, package=package_for(SENTENCES))
        titles = [ch["title"] for ch in plan["chapters"]]
        self.assertTrue(
            any("Jellyfish" in title for title in titles), titles
        )

    def test_operator_chapters_win_over_auto(self):
        mine = [{"sentence": 3, "title": "My Own Chapter"}]
        plan = produce.build_plan(
            SCRIPT, package=package_for(SENTENCES), chapters=mine
        )
        self.assertEqual(plan["chapters"], mine)
        self.assertEqual(plan["mm20"]["chapters_source"], "operator")

    def test_short_script_stays_chapterless(self):
        short = "One hook question? A single fact follows. " + CTA
        plan = produce.build_plan(short)
        self.assertEqual(plan["chapters"], [])
        self.assertEqual(plan["mm20"]["chapters_source"], "none")

    def test_derive_chapters_needs_two_groups(self):
        scenes = [{"mm20_sentence_numbers": [1, 2, 3, 4, 5, 6, 7, 8]}]
        self.assertEqual(produce.derive_chapters(scenes, SENTENCES), [])


class ChapterOverlayFormatTests(unittest.TestCase):
    def _events(self, count):
        return [
            {"start": index * 5.0, "end": index * 5.0 + 4.0, "text": "x"}
            for index in range(count)
        ]

    def test_two_part_label_and_title_with_fade(self):
        plan = {"chapters": [{"sentence": 2, "title": "The Giants"},
                             {"sentence": 4, "title": "The Sting"}]}
        events = produce.chapter_overlay_events(plan, self._events(6))
        self.assertEqual(len(events), 2)
        first = events[0]
        self.assertIn("CHAPTER 1", first)
        self.assertIn("THE GIANTS", first)
        self.assertIn(r"\fad(", first)
        # Label is smaller than the title and not bold; title is bold.
        self.assertIn(r"\fs" + str(produce.CHAPTER_LABEL_FONT_SIZE), first)
        self.assertIn(r"\fs" + str(produce.CHAPTER_FONT_SIZE), first)
        self.assertIn(r"\b0", first)
        self.assertIn(r"\b1", first)
        self.assertIn("CHAPTER 2", events[1])

    def test_chapter_box_still_inside_safe_zone(self):
        self.assertEqual(produce.safe_zone_problems(), [])


class ChapterGateTests(unittest.TestCase):
    def test_gate_passes_when_auto_chapter_overlays_are_in_the_cut(self):
        plan = produce.build_plan(SCRIPT, package=package_for(SENTENCES))
        events = [
            {"start": index * 5.0, "end": index * 5.0 + 4.0, "text": "x"}
            for index in range(len(SENTENCES))
        ]
        overlay_lines = produce.chapter_overlay_events(plan, events)
        self.assertTrue(overlay_lines)
        with tempfile.TemporaryDirectory() as tmp:
            captions = Path(tmp) / "captions.ass"
            captions.write_text("\n".join(overlay_lines), encoding="utf-8")
            gates = produce.mm20_quality_gates(plan, captions)
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_chapter_overlays_present"], "pass")


if __name__ == "__main__":
    unittest.main()
