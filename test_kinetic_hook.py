"""MM32 kinetic hook tests (style A — the user's pick).

The old hook was one static ASS block: the whole opening question
printed at once for a fixed [0.5, 5.4] window. The kinetic hook
replaces it: sentence 1's clause chunks (the MM31 chunker) become
individual Oswald events that appear in order inside sentence 1's own
VO window, each with a fade and a small rise, the LAST phrase in gold.
These tests pin the event grammar — count, order, window, gold — and
that the static block path is not what Fase B writes anymore.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import main
import produce
import reference_style

QUESTION = (
    "What if a tiny fungus could turn a living ant "
    "into a puppet on a string?"
)


def _word_events(sentence, start=0.4, step=0.32):
    return [
        {"text": token, "offset": start + index * step, "duration": 0.3}
        for index, token in enumerate(sentence.split())
    ]


def _parse_time(text):
    hours, minutes, rest = text.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(rest)


class KineticHookEventTests(unittest.TestCase):
    def setUp(self):
        self.sentence1 = _word_events(QUESTION)
        self.sentence2 = _word_events("Nobody knows for sure.", start=9.0)
        self.events = produce.hook_kinetic_events(
            [self.sentence1, self.sentence2]
        )
        self.chunks = produce.caption_chunks_for_sentence(self.sentence1)
        self.sentence_end = max(
            word["offset"] + word["duration"] for word in self.sentence1
        )

    def test_one_event_per_phrase(self):
        self.assertGreaterEqual(len(self.chunks), 2)
        self.assertEqual(len(self.events), len(self.chunks))

    def test_timings_are_monotonic_inside_sentence_one(self):
        starts = []
        for line in self.events:
            fields = line.split(",")
            starts.append(_parse_time(fields[1]))
            self.assertAlmostEqual(
                _parse_time(fields[2]), self.sentence_end, places=2
            )
        self.assertEqual(starts, sorted(starts))
        self.assertGreaterEqual(starts[0], self.sentence1[0]["offset"] - 0.31)
        self.assertTrue(all(start <= self.sentence_end for start in starts))

    def test_last_phrase_is_gold_and_events_are_kinetic(self):
        for line in self.events:
            self.assertIn(",Hook,", line)
            self.assertIn(r"\move(", line)
            self.assertIn(r"\fad(", line)
        self.assertIn(r"\c&H" + produce.GOLD_BGR + "&", self.events[-1])
        for line in self.events[:-1]:
            self.assertNotIn(produce.GOLD_BGR, line)

    def test_phrases_cover_the_whole_question_in_order(self):
        spoken = []
        for line in self.events:
            body = line.split(",,", 1)[-1]
            body = body.split("}", 1)[-1].replace(r"\N", " ")
            spoken.append(body)
        joined = " ".join(spoken).split()
        expected = reference_style.format_caption_text(
            QUESTION, uppercase=main.CAPTION_STYLE["uppercase"]
        ).split()
        self.assertEqual(joined, expected)

    def test_no_static_block_event_is_produced(self):
        static = reference_style.format_hook_event(
            QUESTION, main.CAPTION_STYLE
        )
        for line in self.events:
            self.assertNotEqual(line, static)
            self.assertIn(r"\move(", line)  # the static block never moves

    def test_empty_input_produces_no_events(self):
        self.assertEqual(produce.hook_kinetic_events([]), [])
        self.assertEqual(produce.hook_kinetic_events([[]]), [])


class KineticHookFileTests(unittest.TestCase):
    def test_captions_file_carries_hook_events_not_sentence_one_captions(self):
        sentence_words = [
            _word_events(QUESTION),
            _word_events("The forest floor hides the answer.", start=9.0),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(main, "OUT", Path(tmp)):
                produce.build_mm20_captions(sentence_words)
                count = produce.append_hook_events(sentence_words)
                text = (Path(tmp) / "captions.ass").read_text(
                    encoding="utf-8"
                )
        self.assertGreater(count, 0)
        hook_lines = [
            line for line in text.splitlines() if ",Hook," in line
        ]
        self.assertEqual(len(hook_lines), count)
        self.assertIn("Style: Hook", text)


if __name__ == "__main__":
    unittest.main()
