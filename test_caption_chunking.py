"""Caption chunking tests (edit/caption skill + shorts distillation).

Pre-MM31 Fase B captions were grouped greedily by word count and wrapped
at 24 chars, which split clauses wherever the count ran out. The chunker
segments on clause boundaries, wraps to at most two lines of ~32 chars,
never orphans a one-word line, and never separates a discourse fragment
like "- instead," from the clause it introduces.
"""

import unittest

import produce


def _words(sentence, step=0.3):
    return [
        {"text": token, "offset": index * step, "duration": step}
        for index, token in enumerate(sentence.split())
    ]


def _chunk_texts(sentence):
    chunks = produce.caption_chunks_for_sentence(_words(sentence))
    return [
        " ".join(str(word["text"]) for word in chunk) for chunk in chunks
    ]


MYCELIUM = (
    "Unlike plants, fungi lack chlorophyll and cannot perform "
    "photosynthesis — instead, they absorb nutrients through branching "
    "networks called mycelium."
)

LONG_SENTENCE = (
    "Deep beneath the forest floor, a single fungus can spread through "
    "the soil for kilometres, trading nutrients with the roots of trees "
    "and quietly deciding which seedlings will live and which will fade."
)


class ChunkingContractTests(unittest.TestCase):
    def assert_contract(self, sentence):
        texts = _chunk_texts(sentence)
        self.assertTrue(texts)
        for text in texts:
            lines = produce._wrap_caption_lines(text)
            self.assertIsNotNone(lines, text)
            self.assertLessEqual(len(lines), 2, text)
            for line in lines:
                self.assertLessEqual(len(line), produce.CAPTION_LINE_CHARS, line)
                if len(text.split()) >= 4:
                    self.assertGreater(len(line.split()), 1, line)
        # Nothing was lost or reordered.
        self.assertEqual(" ".join(texts).split(), sentence.split())
        return texts

    def test_mycelium_sentence_chunks_cleanly(self):
        texts = self.assert_contract(MYCELIUM)
        # The fragment is not separated from its clause: whichever chunk
        # carries "instead," also carries the clause it introduces.
        carrier = next(text for text in texts if "instead," in text)
        self.assertIn("they absorb nutrients", carrier)
        # And no chunk is just the fragment.
        self.assertNotIn("— instead,", [text.strip() for text in texts])

    def test_long_sentence_chunks_cleanly(self):
        texts = self.assert_contract(LONG_SENTENCE)
        self.assertGreaterEqual(len(texts), 2)

    def test_short_sentence_stays_one_chunk(self):
        texts = _chunk_texts("The forest is never truly quiet.")
        self.assertEqual(texts, ["The forest is never truly quiet."])


class CaptionFileTests(unittest.TestCase):
    def test_build_mm20_captions_uses_the_chunker(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        import main

        first = _words(MYCELIUM, step=0.42)
        second = [
            {"text": token, "offset": 10.2 + index * 0.3, "duration": 0.3}
            for index, token in enumerate("It never sleeps.".split())
        ]
        sentence_words = [first, second]
        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(main, "OUT", Path(temp_dir)):
            count = produce.build_mm20_captions(sentence_words)
            # MM32: build_vo_timeline appends the kinetic hook events
            # (sentence 1's chunks, shown large) right after the
            # captions; mirror that real sequence here.
            hook_count = produce.append_hook_events(sentence_words)
            ass = (Path(temp_dir) / "captions.ass").read_text(encoding="utf-8")
        dialogue = [
            line for line in ass.splitlines() if line.startswith("Dialogue:")
        ]
        self.assertEqual(count + hook_count, len(dialogue))
        self.assertGreater(hook_count, 0)
        self.assertGreaterEqual(count, 1)
        for line in dialogue:
            if ",Default," not in line:
                continue  # hook phrases carry override tags; see test_kinetic_hook
            text = line.rsplit(",", 1)[-1]
            self.assertLessEqual(text.count(r"\N") + 1, 2, line)
            for part in text.split(r"\N"):
                self.assertLessEqual(
                    len(part), produce.CAPTION_LINE_CHARS, line
                )


if __name__ == "__main__":
    unittest.main()
