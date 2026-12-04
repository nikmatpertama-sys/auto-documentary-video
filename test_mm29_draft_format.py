"""MM29 regression tests: the Fase A draft format the operator asked for.

Production complaint (user, 2026-12-04): editing the draft was painful
because the script came as numbered sentences with the source and the
visual intent glued onto every sentence. The new format: the script is
unnumbered plain paragraphs separated by blank lines, and the visuals
and the sources are two separate lists below the script, numbered by
the paragraph they belong to. Internally the package still carries the
per-sentence records Fase B consumes — each sentence inherits its
paragraph's visual and source.

All provider calls are mocked or absent: these tests prove parsing,
validation, chat rendering and the Fase B hand-off, nothing live.
"""

import unittest

import mm20_produce as produce
import mm20_script as phase_a

ANSWER = """DOCUMENTARY TITLE:
The Mountain That Breathes Fire

DOCUMENTARY SCRIPT:
What if a mountain could tear itself open in a single night?

**Lava is molten rock that reaches the surface during an eruption.** **<u>Some eruptions release more energy in a day than every power plant on Earth combined.</u>**

Villagers living in the volcano's shadow watch the summit every morning. Their harvest depends on the ash that also threatens them.

What would you like to discover next? Let us know in the comments!

WORD COUNT:
71

MOOD:
tense

VISUAL PLAN:
1. Aerial footage of a volcano crater at dawn
2. River of glowing lava flowing at night
3. Farmers working volcanic soil below the summit
4. Volcano wide shot, berbagi klip dengan paragraf sebelumnya

SOURCES & REFERENCES:
1. Smithsonian Institution — Global Volcanism Program (https://volcano.si.edu/)
2. USGS — Volcano Hazards Program (https://www.usgs.gov/volcanoes)
3. Smithsonian Institution — Global Volcanism Program (https://volcano.si.edu/)
4. Smithsonian Institution — Global Volcanism Program (https://volcano.si.edu/)
"""

ONE_LINE_ANSWER = ANSWER.replace(
    "in a single night?\n\n**Lava", "in a single night?\n**Lava"
).replace(
    "combined.</u>**\n\nVillagers", "combined.</u>**\nVillagers"
).replace(
    "threatens them.\n\nWhat would you", "threatens them.\nWhat would you"
)


class ParagraphParsingTests(unittest.TestCase):
    def test_paragraphs_split_and_sentences_inherit(self):
        package = phase_a.parse_script_package(ANSWER, topic="letusan gunung berapi")
        self.assertEqual(package["paragraph_count"], 4)
        self.assertEqual(package["sentence_count"], 7)
        self.assertEqual(phase_a.validate_script_package(package), [])
        second = package["sentences"][1]
        self.assertEqual(second["paragraph"], 2)
        self.assertEqual(second["visual"], "River of glowing lava flowing at night")
        self.assertEqual(second["source_url"], "https://www.usgs.gov/volcanoes")
        self.assertIn("lava", second["search_visual"])
        paragraph = package["paragraphs"][1]
        self.assertEqual(paragraph["sentence_numbers"], [2, 3])
        self.assertEqual(paragraph["source_url"], "https://www.usgs.gov/volcanoes")
        self.assertNotIn("**", package["script_clean"])
        kinds = {fact["kind"] for fact in package["facts"]}
        self.assertEqual(kinds, {"common", "surprising"})

    def test_share_derivation_within_and_between_paragraphs(self):
        package = phase_a.parse_script_package(ANSWER)
        shares = [r["share_with_previous"] for r in package["sentences"]]
        # Sentence 1 never shares; sentence 3 rides on its paragraph's
        # clip; sentence 4 opens a new paragraph without a share marker;
        # sentence 6 opens the CTA paragraph, which the plan marks as
        # sharing with the previous paragraph.
        self.assertEqual(shares, [False, False, True, False, True, True, True])

    def test_one_line_per_paragraph_body_still_splits(self):
        package = phase_a.parse_script_package(ONE_LINE_ANSWER)
        self.assertEqual(package["paragraph_count"], 4)
        self.assertEqual(package["sentence_count"], 7)
        self.assertEqual(phase_a.validate_script_package(package), [])


class ParagraphValidationTests(unittest.TestCase):
    def test_paragraph_without_visual_is_rejected(self):
        answer = ANSWER.replace(
            "3. Farmers working volcanic soil below the summit\n", ""
        )
        package = phase_a.parse_script_package(answer)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(
            any("Paragraph 3" in p and "visual" in p for p in problems),
            problems,
        )

    def test_paragraph_without_source_is_rejected(self):
        answer = ANSWER.replace(
            "2. USGS — Volcano Hazards Program (https://www.usgs.gov/volcanoes)\n",
            "",
        )
        package = phase_a.parse_script_package(answer)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(
            any("Paragraph 2" in p and "source" in p for p in problems),
            problems,
        )


class ChatRenderTests(unittest.TestCase):
    def test_render_layout_and_fact_check_flag_on_source_entry(self):
        package = phase_a.parse_script_package(ANSWER)
        package["fact_check"] = {
            "overall": "revise", "supported": 1, "checked": 2,
        }
        for record in package["sentences"]:
            record["fact_check"] = None
        package["sentences"][1]["fact_check"] = {
            "verdict": "unsupported", "claims": [],
        }
        text = phase_a.render_chat_draft(package)
        # Unnumbered paragraphs, markup intact, script before the lists.
        self.assertNotIn("**1.**", text)
        self.assertIn("**Lava is molten rock", text)
        script_at = text.index("What if a mountain")
        visuals_at = text.index("**Visual per paragraf:**")
        sources_at = text.index("**Sumber per paragraf:**")
        self.assertLess(script_at, visuals_at)
        self.assertLess(visuals_at, sources_at)
        self.assertIn("2. River of glowing lava flowing at night", text)
        flagged = [
            line for line in text.splitlines()
            if line.startswith("2. USGS")
        ]
        self.assertEqual(len(flagged), 1)
        self.assertIn("⚠️ Fact-check: unsupported", flagged[0])
        self.assertIn("periksa paragraf ini", flagged[0])
        self.assertIn("Sumber (frame penutup video)", text)


class FaseBCompatibilityTests(unittest.TestCase):
    def test_parser_output_groups_into_paragraph_units(self):
        package = phase_a.parse_script_package(ANSWER, topic="letusan gunung berapi")
        sentences = [r["sentence"] for r in package["sentences"]]
        groups = produce.group_sentences(sentences, package)
        # Paragraph 2's two sentences form one group on the paragraph's
        # visual; the CTA paragraph shares the previous paragraph's
        # clip, so it joins that group (the old plan marker semantics).
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[1]["sentence_numbers"], [2, 3])
        self.assertEqual(
            groups[1]["visual"], "River of glowing lava flowing at night"
        )
        self.assertIn("lava", groups[1]["search_visual"])
        self.assertEqual(groups[2]["sentence_numbers"], [4, 5, 6, 7])

    def test_parser_output_builds_a_fase_b_plan(self):
        package = phase_a.parse_script_package(ANSWER, topic="letusan gunung berapi")
        plan = produce.build_plan(package["script_clean"], package)
        self.assertEqual(len(plan["scenes"]), 3)
        self.assertEqual(plan["title"], "The Mountain That Breathes Fire")
        source_urls = {s["url"] for s in plan["mm20"]["sources"]}
        self.assertIn("https://www.usgs.gov/volcanoes", source_urls)

    def test_pre_mm29_package_still_validates_and_renders(self):
        # A hand-built package in the old shape (sentence records only,
        # no "paragraphs") must keep working through the derivation.
        package = {
            "title": "Old Shape",
            "script_marked": "What if the sea could glow? **It does.** "
                             "What would you like to discover next? "
                             "Let us know in the comments!",
            "script_clean": "What if the sea could glow? It does. "
                            "What would you like to discover next? "
                            "Let us know in the comments!",
            "word_count": 16,
            "mood": "wondrous",
            "mood_raw": "wondrous",
            "sources": [{"paragraphs": [1], "name": "Example",
                         "url": "https://example.org", "raw": ""}],
            "sentences": [
                {"number": n, "sentence": s, "source_name": "Example",
                 "source_url": "https://example.org",
                 "visual": "Glowing sea", "search_visual": "glowing sea",
                 "share_with_previous": False, "fact_check": None}
                for n, s in enumerate(
                    phase_a.split_script_sentences(
                        "What if the sea could glow? It does. "
                        "What would you like to discover next? "
                        "Let us know in the comments!"
                    ), 1)
            ],
            "fact_check": {"overall": "pass", "supported": 0, "checked": 0},
        }
        self.assertEqual(phase_a.validate_script_package(package), [])
        text = phase_a.render_chat_draft(package)
        self.assertIn("**Visual per paragraf:**", text)
        self.assertIn("**Sumber per paragraf:**", text)


if __name__ == "__main__":
    unittest.main()
