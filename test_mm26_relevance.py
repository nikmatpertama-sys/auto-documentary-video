"""MM26 regression tests: relevance fixed upstream + MM25 visual defects.

Production evidence (check report on run 47252944832): the Fase A visual
intents are stage directions no catalogue can film ("Split-screen:
Nomura's jellyfish next to an adult human silhouette for scale",
"lower-third cites detikInet"), verification judged candidates against
those same abstractions, and no query ever used the species' Latin
names — so a bearded man's portrait passed as "human scale" and a hydra
microscopy still passed as jellyfish tentacles. These tests pin the
filmable normalisation and the Latin-name query path on the REAL
jellyfish draft package intents.
"""

import unittest

import footage_queries
import main
import mm20_produce as produce
import mm20_script

# The real visual intents of the giant-jellyfish draft package
# (Fase A run 47148560932), verbatim.
REAL_INTENTS = {
    1: "Low-angle underwater shot of a bus-sized jellyfish silhouette "
       "drifting through dark blue water, with a faint bus-scale shadow "
       "for comparison.",
    2: "News-style underwater clip of a giant jellyfish pulsing in deep "
       "water; lower-third cites detikInet.",
    3: "Slow push-in on the jellyfish bell as tentacles trail out of frame.",
    4: "Measured graphic overlay beside lion’s mane jellyfish footage, "
       "with a 36-meter marker extending across the screen.",
    5: "Macro shot of tentacles; animated neurotoxin warning icon "
       "appears near the stinging cells.",
    6: "Split-screen: Nomura’s jellyfish next to an adult human "
       "silhouette for scale.",
    7: "Wide shot of jellyfish drifting in open blue water, light rays "
       "cutting through the surface.",
    8: "Return to the bus-sized jellyfish silhouette; match cut from a "
       "passing bus shape to the drifting jellyfish.",
    9: "Slow orbit around the giant jellyfish as the music swells.",
    10: "Calm ocean surface with a comment icon overlay and on-screen "
        "prompt for viewer suggestions.",
}

EXPECTED_SEARCH = {
    1: "bus-sized jellyfish drifting through dark blue water",
    2: "giant jellyfish pulsing in deep water",
    3: "jellyfish bell as tentacles trail",
    4: "lion’s mane jellyfish",
    5: "tentacles",
    6: "Nomura’s jellyfish",
    7: "jellyfish drifting in open blue water, "
       "light rays cutting through the surface",
    8: "bus-sized jellyfish",
    9: "giant jellyfish",
    10: "Calm ocean surface",
}

STAGE_WORDS = (
    "split-screen", "overlay", "lower-third", "graphic", "icon",
    "animated", "marker", "on-screen", "prompt", "cites", "silhouette",
    "for comparison", "for scale", "match cut", "news-style",
)


class SearchVisualTests(unittest.TestCase):
    def test_real_intents_normalise_to_filmable_phrases(self):
        for number, intent in REAL_INTENTS.items():
            with self.subTest(sentence=number):
                self.assertEqual(
                    mm20_script.normalize_search_visual(intent),
                    EXPECTED_SEARCH[number],
                )

    def test_no_stage_vocabulary_survives(self):
        for intent in REAL_INTENTS.values():
            cleaned = mm20_script.normalize_search_visual(intent).lower()
            for word in STAGE_WORDS:
                self.assertNotIn(word, cleaned, intent)

    def test_already_filmable_intent_is_untouched(self):
        intent = "Fishing boats hauling nets full of jellyfish"
        self.assertEqual(
            mm20_script.normalize_search_visual(intent), intent
        )

    def test_pure_staging_intent_normalises_to_empty(self):
        self.assertEqual(
            mm20_script.normalize_search_visual(
                "Animated diagram of the water cycle with text labels"
            ),
            "",
        )
        self.assertEqual(mm20_script.normalize_search_visual(""), "")
        self.assertEqual(mm20_script.normalize_search_visual(None), "")

    def test_parse_package_records_search_visual_and_keeps_intent(self):
        raw = (
            "DOCUMENTARY TITLE: Giants\n"
            "DOCUMENTARY SCRIPT: \"What if a giant jellyfish could "
            "drift? Nomura’s jellyfish can grow as large as an adult "
            "human. What would you like to discover next? Let us know "
            "in the comments!\"\n"
            "WORD COUNT: 24\n"
            "MOOD: wondrous\n"
            "SOURCES & REFERENCES: 1-2 Example (https://example.org)\n"
            "SENTENCE & VISUAL PLAN:\n"
            "1. What if a giant jellyfish could drift?\n"
            "- Source: Example (https://example.org)\n"
            "- Visual: Low-angle underwater shot of a bus-sized jellyfish "
            "silhouette drifting through dark blue water, with a faint "
            "bus-scale shadow for comparison.\n"
            "2. Nomura’s jellyfish can grow as large as an adult human.\n"
            "- Source: Example (https://example.org)\n"
            "- Visual: Split-screen: Nomura’s jellyfish next to an adult "
            "human silhouette for scale.\n"
        )
        package = mm20_script.parse_script_package(raw)
        first, second = package["sentences"][0], package["sentences"][1]
        self.assertEqual(first["visual"], REAL_INTENTS[1])
        self.assertEqual(first["search_visual"], EXPECTED_SEARCH[1])
        self.assertEqual(second["visual"], REAL_INTENTS[6])
        self.assertEqual(second["search_visual"], EXPECTED_SEARCH[6])


class LatinNameQueryTests(unittest.TestCase):
    def test_scientific_names_for_known_species(self):
        self.assertEqual(
            footage_queries.scientific_names_for(
                "Lion’s mane jellyfish can reach a body length of "
                "36 meters"
            ),
            ["Cyanea capillata"],
        )
        self.assertEqual(
            footage_queries.scientific_names_for(
                "Another giant, Nomura’s jellyfish can grow as large "
                "as an adult human"
            ),
            ["Nemopilema nomurai"],
        )
        self.assertEqual(
            footage_queries.scientific_names_for(
                "What if a giant jellyfish as large as a bus could "
                "drift through the deep sea?"
            ),
            ["Stygiomedusa gigantea"],
        )

    def test_research_plan_searches_the_latin_name(self):
        scene = {
            "narration": "Lion’s mane jellyfish can reach a body "
                         "length of 36 meters.",
            "visual_query": "lion’s mane jellyfish",
        }
        plan = footage_queries.build_visual_research_plan(scene)
        entries = footage_queries.queries_from_visual_plan(plan, limit=6)
        queries = [entry["query"] for entry in entries]
        self.assertIn("Cyanea capillata footage", queries)

    def test_build_plan_primary_query_is_filmable_and_latin_follows(self):
        package = {
            "title": "Giants Without Bones",
            "mood": "wondrous",
            "sentences": [
                {
                    "number": 1,
                    "sentence": "What if a giant jellyfish as large as "
                                "a bus could drift?",
                    "source_name": "Example",
                    "source_url": "https://example.org",
                    "visual": REAL_INTENTS[1],
                    "share_with_previous": False,
                },
                {
                    "number": 2,
                    "sentence": "Lion’s mane jellyfish can reach a body "
                                "length of 36 meters.",
                    "source_name": "Example",
                    "source_url": "https://example.org",
                    "visual": REAL_INTENTS[4],
                    "share_with_previous": False,
                },
            ],
            "fact_check": {"status": "pass"},
        }
        script = (
            "What if a giant jellyfish as large as a bus could drift? "
            "Lion’s mane jellyfish can reach a body length of 36 meters. "
            + mm20_script.COMMENT_CTA
        )
        plan = produce.build_plan(script, package=package)
        first, second = plan["scenes"][0], plan["scenes"][1]
        self.assertEqual(first["visual_query"], EXPECTED_SEARCH[1])
        self.assertEqual(first["mm20_visual_intent"], REAL_INTENTS[1])
        self.assertIn("Stygiomedusa gigantea footage",
                      first["visual_queries"])
        self.assertEqual(second["visual_query"], EXPECTED_SEARCH[4])
        self.assertIn("Cyanea capillata footage",
                      second["visual_queries"])

    def test_pre_mm26_package_without_search_visual_is_recomputed(self):
        package = {
            "title": "Giants",
            "mood": "wondrous",
            "sentences": [{
                "number": 1,
                "sentence": "What if a giant jellyfish could drift?",
                "source_name": "Example",
                "source_url": "https://example.org",
                "visual": REAL_INTENTS[6],
                "share_with_previous": False,
            }],
            "fact_check": {"status": "pass"},
        }
        groups = produce.group_sentences(
            ["What if a giant jellyfish could drift?"], package
        )
        self.assertEqual(groups[0]["visual"], REAL_INTENTS[6])
        self.assertEqual(groups[0]["search_visual"], EXPECTED_SEARCH[6])


class PortraitDominanceGateTests(unittest.TestCase):
    """Fix 3(ii): a PASS whose own reason describes a human portrait is
    rejected unless the scene's concrete query asks for a person."""

    def test_portrait_reason_rejected_for_a_jellyfish_scene(self):
        scene = {"visual_query": "Nomura’s jellyfish"}
        reason = (
            "The frames show a close-up of a bearded man, a portrait of "
            "a person filling the frame."
        )
        note = main.portrait_dominance_rejection(
            scene, "Nomura’s jellyfish", reason
        )
        self.assertIsNotNone(note)
        self.assertIn("human_portrait_dominant", note)

    def test_prompt_phrase_triggers_the_gate(self):
        scene = {"visual_query": "giant jellyfish pulsing in deep water"}
        note = main.portrait_dominance_rejection(
            scene, "giant jellyfish",
            "human portrait dominant in all sampled frames",
        )
        self.assertIsNotNone(note)

    def test_portrait_stands_when_the_query_asks_for_a_person(self):
        scene = {"visual_query": "portrait of a fisherman at dawn"}
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "portrait of a fisherman at dawn",
            "A portrait of a man fills the frame.",
        ))
        scene = {"visual_query": "scientist examining a specimen"}
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "scientist examining a specimen",
            "A headshot of the researcher is visible.",
        ))

    def test_ordinary_reasons_are_untouched(self):
        scene = {"visual_query": "tentacles"}
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "tentacles",
            "The frames show long tentacles trailing in the current.",
        ))
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "tentacles", "",
        ))

    def test_threshold_is_not_lowered(self):
        self.assertGreaterEqual(main.VISION_MIN_CONFIDENCE, 0.72)


if __name__ == "__main__":
    unittest.main()
