"""MM20 Fase A (script phase) regression tests.

All provider calls are mocked: these tests prove the parsing, contract
validation, markup stripping and chat-draft rendering of mm20_script.py,
not any live provider behaviour.
"""

import unittest
from unittest import mock

import mm20_script as phase_a

SAMPLE_ANSWER = """DOCUMENTARY TITLE:
The Night the Ocean Glows

DOCUMENTARY SCRIPT:
What if the sea could switch on its own lights? **Along dark tropical coasts, millions of tiny plankton drift in the warm surface water.** **<u>When a wave breaks, each cell flashes blue for a tenth of a second, turning the whole shoreline into liquid lightning.</u>** Sailors once feared these glowing seas. Today scientists read them as a living signal of a healthy ocean. What would you like to discover next? Let us know in the comments!

WORD COUNT:
61

MOOD:
mysterious

SOURCES & REFERENCES:
- Kalimat 2: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
- Kalimat 3: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
- Kalimat 4: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
- Kalimat 5: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)

SENTENCE & VISUAL PLAN:
1. What if the sea could switch on its own lights?
   Sumber: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
   Visual: Night ocean shoreline with glowing blue waves
2. Along dark tropical coasts, millions of tiny plankton drift in the warm surface water.
   Sumber: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
   Visual: Plankton drifting in dark water close up
3. When a wave breaks, each cell flashes blue for a tenth of a second, turning the whole shoreline into liquid lightning.
   Sumber: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
   Visual: Breaking wave glowing electric blue at night
4. Sailors once feared these glowing seas.
   Sumber: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
   Visual: Old sailing ship on a night sea
5. Today scientists read them as a living signal of a healthy ocean.
   Sumber: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
   Visual: Marine biologist sampling glowing water at night
6. What would you like to discover next? Let us know in the comments!
   Sumber: Wikipedia — Bioluminescence (https://en.wikipedia.org/wiki/Bioluminescence)
   Visual: Glowing shoreline wide shot, berbagi klip dengan kalimat sebelumnya
"""


class MarkupTests(unittest.TestCase):
    def test_strip_fact_markup_kinds_and_clean_text(self):
        marked = (
            "What if? **The sky is blue.** "
            "**<u>One bolt carries a billion joules.</u>** Done."
        )
        clean, facts = phase_a.strip_fact_markup(marked)
        self.assertEqual(
            clean,
            "What if? The sky is blue. One bolt carries a billion joules. Done.",
        )
        self.assertEqual(
            facts,
            [
                {"text": "The sky is blue.", "kind": "common"},
                {"text": "One bolt carries a billion joules.", "kind": "surprising"},
            ],
        )

    def test_marked_sentences_keep_their_markup(self):
        package = phase_a.parse_script_package(SAMPLE_ANSWER)
        marked = phase_a._marked_sentences(package)
        self.assertIn("**Along dark tropical coasts", marked[2])
        self.assertIn("<u>", marked[3])
        self.assertNotIn("**", marked[1])


class ParseAndValidateTests(unittest.TestCase):
    def test_parse_full_package(self):
        package = phase_a.parse_script_package(SAMPLE_ANSWER)
        self.assertEqual(package["title"], "The Night the Ocean Glows")
        self.assertEqual(package["mood"], "mysterious")
        self.assertEqual(package["sentence_count"], 7)
        # Word count is computed from the clean script, never trusted.
        self.assertEqual(
            package["word_count"], phase_a.count_words(package["script_clean"])
        )
        self.assertLessEqual(package["word_count"], 250)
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

    def test_overlong_script_is_rejected(self):
        answer = SAMPLE_ANSWER.replace(
            "Sailors once feared these glowing seas.",
            "Sailors once feared these glowing seas. " + "The sea glowed on. " * 80,
        )
        package = phase_a.parse_script_package(answer)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(any("250" in problem for problem in problems), problems)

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
        self.assertIn("**1.** What if the sea", text)
        self.assertIn("- Sumber: Wikipedia", text)
        self.assertIn("- Visual: Night ocean shoreline", text)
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
