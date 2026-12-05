"""MM20 Fase A (script phase) regression tests.

All provider calls are mocked: these tests prove the parsing, contract
validation, markup stripping and chat-draft rendering of script.py,
not any live provider behaviour.
"""

import unittest
from unittest import mock

import script as phase_a

SAMPLE_ANSWER = """DOCUMENTARY TITLE:
The Night the Ocean Glows

DOCUMENTARY SCRIPT:
What if the sea could switch on its own lights? [**WAH**: One breaking wave can light an entire bay electric blue.]

[**UMUM**: The glow comes from tiny plankton called dinoflagellates drifting in warm surface water.] One litre of seawater can hold over 100,000 of these cells.

[**UMUM**: For centuries, sailors reported seas that burned with cold fire at night.] Many captains dismissed the tales as superstition and rum.

Inside each cell, a chemical called luciferin waits for oxygen and motion. A wave strike mixes them, flashing for a tenth of a second.

The flash is not decoration, because it works like a burglar alarm. It startles grazers and summons bigger hunters toward the attacker.

But the strangest glow of all never happens at the surface. It burns in the deep ocean, where no waves ever reach.

Satellites have caught it from orbit. [**WAH**: In 1995, one satellite photographed a glowing patch of ocean larger than 15,000 square kilometres.]

So the ocean does not need the moon to shine at night. What would you like to discover next? Let us know in the comments!

WORD COUNT:
179

MOOD:
mysterious

VISUAL PLAN:
1. Night ocean shoreline with glowing blue waves
2. Microscopic plankton drifting in warm seawater
3. Old sailing ship on a glowing sea at night
4. Breaking wave glowing electric blue at night
5. Fish startled by a flash of blue light
6. Deep ocean darkness far below the surface
7. Satellite view of a glowing ocean patch
8. Glowing shoreline wide shot, berbagi klip dengan paragraf sebelumnya

SOURCES & REFERENCES:
1. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
2. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
3. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
4. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
5. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
6. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
7. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
8. Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
"""


class MarkupTests(unittest.TestCase):
    def test_strip_fact_markup_kinds_and_clean_text(self):
        marked = (
            "What if? [**UMUM**: The sky is blue.] "
            "[**WAH**: One bolt carries a billion joules.] Done."
        )
        clean, facts = phase_a.strip_fact_markup(marked)
        self.assertEqual(
            clean,
            "What if? The sky is blue. One bolt carries a billion joules. Done.",
        )
        self.assertEqual(
            facts,
            [
                {"text": "The sky is blue.", "kind": "common", "word_index": 2},
                {"text": "One bolt carries a billion joules.",
                 "kind": "surprising", "word_index": 6},
            ],
        )
        # The labels and brackets are edit aids only: they never count
        # as words of the clean script.
        self.assertEqual(phase_a.count_words(clean), 13)

    def test_marked_sentences_keep_their_markup(self):
        package = phase_a.parse_script_package(SAMPLE_ANSWER)
        marked = phase_a._marked_sentences(package)
        self.assertIn("[**WAH**:", marked[2])
        self.assertIn("[**UMUM**:", marked[3])
        self.assertNotIn("**", marked[1])


class ParseAndValidateTests(unittest.TestCase):
    def test_parse_full_package(self):
        package = phase_a.parse_script_package(SAMPLE_ANSWER)
        self.assertEqual(package["title"], "The Night the Ocean Glows")
        self.assertEqual(package["mood"], "mysterious")
        self.assertEqual(package["sentence_count"], 17)
        # Word count is computed from the clean script, never trusted.
        self.assertEqual(
            package["word_count"], phase_a.count_words(package["script_clean"])
        )
        self.assertGreaterEqual(package["word_count"], 160)
        self.assertLessEqual(package["word_count"], 180)
        self.assertTrue(package["script_clean"].endswith(phase_a.COMMENT_CTA))
        self.assertNotIn("**", package["script_clean"])
        self.assertNotIn("<u>", package["script_clean"])
        self.assertEqual(package["sentences"][1]["source_url"],
                         "https://en.wikipedia.org/wiki/Bioluminescence")
        self.assertIn("glowing blue waves", package["sentences"][0]["visual"])
        facts = {fact["kind"] for fact in package["facts"]}
        self.assertEqual(facts, {"common", "surprising"})

    def test_valid_package_passes_validation(self):
        package = phase_a.parse_script_package(SAMPLE_ANSWER)
        self.assertEqual(phase_a.validate_script_package(package), [])
        self.assertEqual(phase_a.validate_editorial_rules(package), [])

    def test_overlong_script_is_rejected(self):
        answer = SAMPLE_ANSWER.replace(
            "Many captains dismissed the tales as superstition and rum.",
            "Many captains dismissed the tales as superstition and rum. "
            + "The sea glowed on. " * 80,
        )
        package = phase_a.parse_script_package(answer)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(any("180" in problem for problem in problems), problems)

    def test_missing_cta_is_rejected(self):
        answer = SAMPLE_ANSWER.replace(
            "What would you like to discover next? Let us know in the comments!",
            "Thanks for watching, friends.",
        )
        package = phase_a.parse_script_package(answer)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(any("CTA" in problem for problem in problems), problems)

    def test_missing_hook_is_rejected(self):
        answer = SAMPLE_ANSWER.replace(
            "What if the sea could switch on its own lights?",
            "The sea can switch on its own lights.",
        )
        package = phase_a.parse_script_package(answer)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(any("hook" in problem.lower() for problem in problems), problems)

    def test_unknown_mood_is_rejected(self):
        answer = SAMPLE_ANSWER.replace("mysterious", "spooky")
        package = phase_a.parse_script_package(answer)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(any("MOOD" in problem for problem in problems), problems)


class GenerationTests(unittest.TestCase):
    def test_generate_retries_then_succeeds(self):
        bad = SAMPLE_ANSWER.replace("mysterious", "spooky")
        calls = {"count": 0}

        def fake_call(prompt, label="", prefer=()):
            calls["count"] += 1
            return (bad if calls["count"] == 1 else SAMPLE_ANSWER), "MockProvider"

        with mock.patch.object(phase_a.main, "call_text_with_providers", fake_call), \
                mock.patch.object(phase_a.main, "analyse_script_claims",
                                  return_value={"claims": [], "non_factual": [],
                                                "provider": "mock", "error": None}):
            package = phase_a.generate_script_package(
                "Bioluminescence", {"brief": "brief"}, attempts=2
            )
        self.assertEqual(calls["count"], 2)
        self.assertEqual(package["attempt"], 2)
        self.assertEqual(package["fact_check"]["overall"], "pass")

    def test_chat_draft_is_rinci_and_lists_closing_sources(self):
        package = phase_a.parse_script_package(SAMPLE_ANSWER)
        package["fact_check"] = {"overall": "pass", "supported": 4, "checked": 4}
        for record in package["sentences"]:
            record["fact_check"] = None
        text = phase_a.render_chat_draft(package)
        # MM29: the script is unnumbered plain paragraphs; the visual
        # and source lists sit below it, numbered by paragraph.
        self.assertNotIn("**1.**", text)
        self.assertIn("What if the sea could switch on its own lights?", text)
        self.assertIn("[**UMUM**: The glow comes from tiny plankton", text)
        self.assertIn("**Visual per paragraf:**", text)
        self.assertIn("1. Night ocean shoreline with glowing blue waves", text)
        self.assertIn("**Sumber per paragraf:**", text)
        self.assertIn("1. Wikipedia — Bioluminescence", text)
        self.assertIn("Sumber (frame penutup video)", text)


class PromptFileTests(unittest.TestCase):
    def test_master_prompt_binds_topic_and_brief(self):
        prompt = phase_a.load_master_prompt("Ocean glow", research_brief="BRIEF-X")
        self.assertIn("Ocean glow", prompt)
        self.assertIn("BRIEF-X", prompt)
        self.assertNotIn("[[TOPIC]]", prompt)
        self.assertIn(phase_a.COMMENT_CTA, prompt)


if __name__ == "__main__":
    unittest.main()
