"""MM32 fact pop tests — the chapter overlays' replacement.

Fact pops surface a numeric fact the narration is ALREADY saying, at
the moment it is spoken: digits or number words plus a short label,
the number in gold Oswald, the label following kinetically. Detection
runs on the parasitic-fungi script (the round's reference film): the
"260 species" and "1,500 years" facts MUST be found, a numberless
sentence must produce nothing, the cap of three and the one-sentence
spacing must hold, and each pop's ASS events and SFX cue must exist.
"""

import unittest

import main
import produce

SENTENCES = [
    "What if a tiny fungus could turn a living ant into a puppet?",
    "The genus Cordyceps includes over 260 species of parasitic fungi.",
    "These fungi infect insects and other arthropods, growing inside "
    "their bodies.",
    "Remarkably, diverse variants of Cordyceps have been used in "
    "traditional Chinese medicine for more than 1,500 years.",
    "Once infected, the ant climbs to a leaf above the forest floor.",
]


def _events(sentences, seconds=8.0):
    return [
        {"start": index * seconds, "end": (index + 1) * seconds,
         "text": sentence}
        for index, sentence in enumerate(sentences)
    ]


def _parse_time(text):
    hours, minutes, rest = text.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(rest)


class DetectionTests(unittest.TestCase):
    def test_jamur_parasit_facts_are_detected(self):
        pops = produce.detect_fact_pops(SENTENCES, _events(SENTENCES))
        numbers = [pop["number"] for pop in pops]
        self.assertIn("260", numbers)
        self.assertIn("1,500", numbers)
        by_number = {pop["number"]: pop for pop in pops}
        self.assertEqual(by_number["260"]["label"], "species")
        self.assertEqual(by_number["260"]["sentence"], 2)
        self.assertEqual(by_number["1,500"]["label"], "years")
        self.assertEqual(by_number["1,500"]["sentence"], 4)

    def test_numberless_sentences_produce_no_pop(self):
        sentences = [
            "What if the forest kept a secret?",
            "The fungus waits in the dark soil.",
            "Nothing here is counted at all.",
        ]
        self.assertEqual(
            produce.detect_fact_pops(sentences, _events(sentences)), []
        )

    def test_hook_sentence_never_pops(self):
        sentences = [
            "What if 300 species hid in one forest?",
            "The fungus waits in the dark soil.",
        ]
        self.assertEqual(
            produce.detect_fact_pops(sentences, _events(sentences)), []
        )

    def test_number_words_and_partitives(self):
        sentences = [
            "What if the colony never saw it coming?",
            "Half of them never return to the nest.",
            "The spores drift on the wind for a while.",
            "A single fungus can wait five hundred million years.",
        ]
        pops = produce.detect_fact_pops(sentences, _events(sentences))
        texts = [pop["text"].lower() for pop in pops]
        self.assertTrue(any(t.startswith("half of them") for t in texts))
        self.assertTrue(
            any("five hundred million" in t and "years" in t for t in texts)
        )

    def test_cap_and_spacing_hold(self):
        sentences = ["What if it began quietly?"] + [
            f"Fact {index} counts {index * 10} spores in the soil."
            for index in range(2, 9)
        ]
        pops = produce.detect_fact_pops(sentences, _events(sentences))
        self.assertEqual(len(pops), produce.FACT_POP_MAX_PER_FILM)
        chosen = [pop["sentence"] for pop in pops]
        for first, second in zip(chosen, chosen[1:]):
            self.assertGreaterEqual(
                second - first, produce.FACT_POP_MIN_SENTENCE_DISTANCE
            )

    def test_pop_timing_sits_inside_its_sentence_window(self):
        pops = produce.detect_fact_pops(SENTENCES, _events(SENTENCES))
        events = _events(SENTENCES)
        for pop in pops:
            window = events[pop["sentence"] - 1]
            self.assertGreaterEqual(pop["at"], window["start"])
            self.assertLessEqual(pop["at"], window["end"])
        # "more than 1,500 years" sits near the END of its sentence, so
        # the pop must land in the window's second half — the pop is
        # timed to the spoken fact, not to the sentence start.
        years = next(p for p in pops if p["number"] == "1,500")
        self.assertGreater(years["at"], 24.0 + 4.0)


class EventAndCueTests(unittest.TestCase):
    def test_ass_events_carry_the_gold_number(self):
        pops = produce.detect_fact_pops(SENTENCES, _events(SENTENCES))
        lines = produce.fact_pop_events({"fact_pops": pops})
        self.assertEqual(len(lines), 2 * len(pops))
        gold = [
            line for line in lines
            if r"\c&H" + produce.GOLD_BGR + "&" in line
        ]
        self.assertEqual(len(gold), len(pops))
        for pop, line in zip(pops, gold):
            self.assertIn(pop["number"].upper(), line)
            self.assertIn(",FactPop,", line)
        # Kinetic two-stage: the label event starts after its number.
        for index in range(0, len(lines), 2):
            number_start = _parse_time(lines[index].split(",")[1])
            label_start = _parse_time(lines[index + 1].split(",")[1])
            self.assertAlmostEqual(
                label_start - number_start,
                produce.FACT_POP_LABEL_DELAY, delta=0.02,
            )
            self.assertAlmostEqual(
                number_start, pops[index // 2]["at"], delta=0.011
            )

    def test_fact_hit_sfx_cue_exists_per_pop(self):
        events = main.sfx_event_list(
            90.0, [0.0, 30.0, 60.0],
            closing_start=87.0, fact_starts=[12.5, 40.0],
        )
        hits = [e for e in events if e["kind"] == "fact_hit"]
        self.assertEqual([hit["at"] for hit in hits], [12.5, 40.0])
        # The fact hit is the soft sub hit, not a whoosh or an impact.
        self.assertTrue(
            all(hit["gain_db"] == main.SFX_CHAPTER_HIT_GAIN_DB for hit in hits)
        )


if __name__ == "__main__":
    unittest.main()
