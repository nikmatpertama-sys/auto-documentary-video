"""MM33 Bagian E editorial-rule tests for Fase A.

The locked prompt decisions that a validator can actually enforce:
the 160-180 word range in BOTH directions (under-length drafts are
regenerated with NEW facts from the research brief, never padded),
the hook length cap, the per-paragraph word band, and the designed
retention placement of [WAH] facts — exactly one inside the first
±15 seconds of narration, the biggest one held to the final third.
The label markers themselves are covered in test_script_phase.
"""

import unittest

import script as phase_a


def _package(words=170, hook="What if the sea could glow at night?",
             paragraphs=None, facts=None):
    if paragraphs is None:
        paragraphs = [
            {"number": i + 1, "text": "x", "word_count": 21}
            for i in range(8)
        ]
    if facts is None:
        facts = [
            {"text": "one wave lights the bay", "kind": "surprising",
             "word_index": 12},
            {"text": "a satellite saw a glowing patch larger than a "
                     "small country from orbit",
             "kind": "surprising", "word_index": 140},
            {"text": "plankton drift in warm water", "kind": "common",
             "word_index": 40},
        ]
    script = hook + " " + " ".join(["filler sentence here."] * 40)
    script += " " + phase_a.COMMENT_CTA
    return {
        "title": "T", "script_clean": script, "word_count": words,
        "mood": "mysterious", "mood_raw": "mysterious",
        "sources": [{"name": "S", "url": "https://example.org"}],
        "paragraphs": paragraphs, "facts": facts, "sentences": [],
    }


class WordRangeTests(unittest.TestCase):
    def test_valid_package_has_no_editorial_problems(self):
        self.assertEqual(phase_a.validate_editorial_rules(_package()), [])

    def test_under_range_demands_new_facts_not_padding(self):
        problems = phase_a.validate_editorial_rules(_package(words=120))
        self.assertTrue(
            any("160" in p and "NEW" in p for p in problems), problems
        )

    def test_over_range_is_rejected_by_the_combined_validator(self):
        package = _package(words=220)
        problems = phase_a.validate_script_package(package)
        self.assertTrue(any("180" in p for p in problems), problems)


class HookAndParagraphTests(unittest.TestCase):
    def test_overlong_hook_is_rejected(self):
        hook = ("What if the sea could switch on its own lights and "
                "paint every shoreline on the whole planet bright blue?")
        problems = phase_a.validate_editorial_rules(_package(hook=hook))
        self.assertTrue(any("hook" in p.lower() for p in problems), problems)

    def test_overlong_paragraph_is_rejected(self):
        paragraphs = [{"number": 1, "text": "x", "word_count": 44}]
        problems = phase_a.validate_editorial_rules(
            _package(paragraphs=paragraphs)
        )
        self.assertTrue(
            any("Paragraph 1" in p for p in problems), problems
        )

    def test_stub_paragraph_is_rejected(self):
        paragraphs = [{"number": 1, "text": "x", "word_count": 6}]
        problems = phase_a.validate_editorial_rules(
            _package(paragraphs=paragraphs)
        )
        self.assertTrue(
            any("Paragraph 1" in p for p in problems), problems
        )


class WahPlacementTests(unittest.TestCase):
    def test_two_early_wah_facts_are_rejected(self):
        facts = [
            {"text": "one wave lights the bay", "kind": "surprising",
             "word_index": 12},
            {"text": "the bay turns electric blue", "kind": "surprising",
             "word_index": 20},
            {"text": "a satellite saw a glowing patch larger than a "
                     "small country from orbit",
             "kind": "surprising", "word_index": 140},
        ]
        problems = phase_a.validate_editorial_rules(_package(facts=facts))
        self.assertTrue(
            any("Exactly one [WAH]" in p for p in problems), problems
        )

    def test_no_early_wah_is_rejected(self):
        facts = [
            {"text": "one wave lights the bay", "kind": "surprising",
             "word_index": 60},
            {"text": "a satellite saw a glowing patch larger than a "
                     "small country from orbit",
             "kind": "surprising", "word_index": 140},
        ]
        problems = phase_a.validate_editorial_rules(_package(facts=facts))
        self.assertTrue(
            any("Exactly one [WAH]" in p for p in problems), problems
        )

    def test_biggest_wah_must_wait_for_the_final_third(self):
        facts = [
            {"text": "a satellite saw a glowing patch larger than a "
                     "small country from orbit",
             "kind": "surprising", "word_index": 12},
            {"text": "one wave lights the bay", "kind": "surprising",
             "word_index": 140},
        ]
        problems = phase_a.validate_editorial_rules(_package(facts=facts))
        self.assertTrue(
            any("final" in p and "third" in p for p in problems), problems
        )

    def test_more_than_three_wah_facts_are_rejected(self):
        facts = [
            {"text": "one wave lights the bay", "kind": "surprising",
             "word_index": 12},
            {"text": "the bay turns blue", "kind": "surprising",
             "word_index": 60},
            {"text": "the shore glows green", "kind": "surprising",
             "word_index": 90},
            {"text": "a satellite saw a glowing patch larger than a "
                     "small country from orbit",
             "kind": "surprising", "word_index": 140},
        ]
        problems = phase_a.validate_editorial_rules(_package(facts=facts))
        self.assertTrue(any("2-3" in p for p in problems), problems)

    def test_overlong_sentence_is_rejected(self):
        package = _package()
        package["script_clean"] = (
            "What if the sea could glow at night? "
            "This one sentence keeps adding clause after clause with "
            "more and more detail about plankton and waves and light "
            "and the deep dark ocean beyond the shore tonight. "
            + phase_a.COMMENT_CTA
        )
        problems = phase_a.validate_editorial_rules(package)
        self.assertTrue(
            any("one idea per sentence" in p for p in problems), problems
        )

    def test_a_single_wah_cannot_fill_both_slots(self):
        facts = [
            {"text": "one wave lights the bay", "kind": "surprising",
             "word_index": 12},
        ]
        problems = phase_a.validate_editorial_rules(_package(facts=facts))
        self.assertTrue(
            any("at least two [WAH]" in p for p in problems), problems
        )


if __name__ == "__main__":
    unittest.main()
