"""Tests for subtitle wording and cross-scene footage repetition.

Two defects from the delivered film:

* a scene could reuse the already verified clip of another scene as many times
  as it liked, so the same footage appeared scene after scene;
* burned-in subtitles were built from the TTS provider's word marks, whose text
  can drop punctuation or change a word, so the caption did not read like the
  narration that was actually spoken.
"""

import unittest

import editor
import main


class CaptionWordingTests(unittest.TestCase):
    def test_caption_text_comes_from_the_narration_not_the_provider_marks(self):
        sentence = "Ratu semut meletakkan telur di dalam sarang."
        marks = [
            {"text": "ratu", "start": 0.0, "duration": 0.4},
            {"text": "semut", "start": 0.4, "duration": 0.4},
            {"text": "meletakkan", "start": 0.8, "duration": 0.6},
            {"text": "telur", "start": 1.4, "duration": 0.4},
            {"text": "didalam", "start": 1.8, "duration": 0.4},
            {"text": "sarang", "start": 2.2, "duration": 0.5},
        ]
        words = main.caption_words_for_sentence(sentence, marks, 2.9)
        self.assertEqual(" ".join(item["text"] for item in words), sentence)

    def test_a_mark_count_mismatch_still_spells_the_whole_sentence(self):
        sentence = "Koloni ini bertahan lebih dari sepuluh tahun."
        # A provider mark stream that merged two words into one.
        marks = [
            {"text": "Koloni", "start": 0.0, "duration": 0.4},
            {"text": "ini bertahan", "start": 0.4, "duration": 0.9},
            {"text": "lebih", "start": 1.3, "duration": 0.3},
            {"text": "dari", "start": 1.6, "duration": 0.2},
            {"text": "sepuluh", "start": 1.8, "duration": 0.4},
            {"text": "tahun", "start": 2.2, "duration": 0.5},
        ]
        words = main.caption_words_for_sentence(sentence, marks, 2.9)
        self.assertEqual(" ".join(item["text"] for item in words), sentence)
        self.assertLessEqual(words[-1]["start"] + words[-1]["duration"], 2.95)

    def test_no_word_marks_are_timed_across_the_whole_sentence(self):
        sentence = "Setiap pekerja punya tugasnya sendiri."
        words = main.caption_words_for_sentence(sentence, [], 3.0)
        self.assertEqual(" ".join(item["text"] for item in words), sentence)
        self.assertAlmostEqual(
            words[-1]["start"] + words[-1]["duration"], 3.0, places=2
        )

    def test_an_empty_sentence_produces_no_caption(self):
        self.assertEqual(main.caption_words_for_sentence("   ", [], 1.0), [])


class FootageReuseTests(unittest.TestCase):
    def asset(self, identity="Coverr:abc", duration=12.0):
        source, _, value = identity.partition(":")
        return {
            "scene": 1,
            "path": "scene_01.mp4",
            "hit": {"source": source, "id": value, "duration": duration},
        }

    def test_a_verified_clip_may_cover_only_one_more_scene(self):
        asset = self.asset()
        counts = {}
        self.assertTrue(main.footage_reuse_allowed(asset, counts))
        counts[main.footage_asset_identity(asset)] = 1
        self.assertFalse(main.footage_reuse_allowed(asset, counts))

    def test_a_clip_too_short_for_a_second_shot_is_not_reused(self):
        self.assertFalse(main.footage_reuse_allowed(self.asset(duration=2.4), {}))
        self.assertTrue(main.footage_reuse_allowed(self.asset(duration=9.0), {}))

    def test_an_asset_without_a_downloaded_file_is_not_reusable(self):
        asset = self.asset()
        asset["path"] = ""
        self.assertFalse(main.footage_reuse_allowed(asset, {}))


class ReusedSceneStartsLaterTests(unittest.TestCase):
    def test_a_reused_clip_starts_in_its_back_half(self):
        def probe(path):
            return {
                "duration": 20.0,
                "width": 1920,
                "height": 1080,
                "aspect_ratio": 16 / 9,
                "window": (0.0, 20.0),
            }

        edit = editor.plan_shots(
            {
                "scenes": [
                    {"media_file": "a.mp4", "narration": "one"},
                    {
                        "media_file": "a.mp4",
                        "narration": "two",
                        "reused_footage_from_scene": 1,
                    },
                ]
            },
            [(0.0, 6.0, 6.0), (6.0, 12.0, 6.0)],
            probe=probe,
            fps=30,
            width=1080,
            height=1920,
        )
        reused = [s["in_point"] for s in edit["shots"] if s["scene"] == 2]
        self.assertTrue(reused)
        for point in reused:
            self.assertGreaterEqual(point, 6.0)


if __name__ == "__main__":
    unittest.main()
