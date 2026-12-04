"""MM32 context-aware verifier tests.

Run 47384379559's relevance failures were context failures, not
subject failures: a company logo frame and an incubator passed for the
mycelium sentence, a bowl of mushroom soup passed for the parasitic
invasion sentence, a young jackfruit passed for the Cordyceps genus.
The verifier now reports two structured context fields with every
verdict, and a post-verdict gate rejects on them no matter how high
the confidence is:

- contains_logo_or_dominant_text -> reject (logos and title cards are
  not documentary footage);
- scene_context == food_kitchen under a non-culinary sentence ->
  reject (the soup bowl); the same context under a culinary sentence
  stays allowed.

Candidate sampling must include a frame from the candidate's first
second — that is where channel logos and title cards live.
"""

import unittest
from unittest.mock import patch

import main

FRAMES = [b"\xff\xd8\xff\xd9", b"\xff\xd8\xff\xd9"]

MYCELIUM_SCENE = {
    "visual_query": "branching mycelium network absorbing nutrients",
    "narration": (
        "Instead, they absorb nutrients through branching networks "
        "called mycelium."
    ),
    "mm20_sentence_numbers": [2],
}

INVASION_SCENE = {
    "visual_query": "parasitic fungus growing inside an insect body",
    "narration": "The fungus invades the insect and grows inside its body.",
    "mm20_sentence_numbers": [3],
}

CULINARY_SCENE = {
    "visual_query": "mushroom soup bowl simmering",
    "narration": "The mushroom soup is simmered slowly with herbs.",
    "mm20_sentence_numbers": [4],
}


class ContextGateTests(unittest.TestCase):
    def setUp(self):
        main.VISION_DISABLED_PROVIDERS.clear()
        main.VISION_PROVIDER_COOLDOWN_UNTIL.clear()
        main.VISION_EMPTY_ANSWERS.clear()

    tearDown = setUp

    def _verify(self, scene, reply):
        def groq(provider, api_key, model, frames, prompt, return_json=False):
            return reply

        with patch.object(main, "GROQ_KEYS", ["key"]), \
                patch.object(main, "OPENROUTER_KEYS", []), \
                patch.object(main, "GEMINI_KEYS", []), \
                patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
                patch.object(
                    main, "_verify_with_openai_compatible_vision",
                    side_effect=groq,
                ):
            return main.verify_footage_visually(
                None, scene, scene["visual_query"], "title: parasitic fungi",
                frames_override=FRAMES,
            )

    def test_logo_flag_rejects_despite_high_confidence(self):
        accepted, _conf, reason, _provider = self._verify(MYCELIUM_SCENE, (
            True, 0.95,
            "Visible subject: a branching mycelium network in a dish.",
            {"contains_logo_or_dominant_text": True,
             "scene_context": "indoor_other"},
        ))
        self.assertFalse(accepted)
        self.assertIn("logo_or_dominant_text", reason)

    def test_food_context_rejects_a_nature_sentence(self):
        accepted, _conf, reason, _provider = self._verify(INVASION_SCENE, (
            True, 0.90,
            "Visible subject: sliced mushrooms in a bowl of soup.",
            {"contains_logo_or_dominant_text": False,
             "scene_context": "food_kitchen"},
        ))
        self.assertFalse(accepted)
        self.assertIn("context_mismatch", reason)

    def test_food_context_is_allowed_for_a_culinary_sentence(self):
        accepted, _conf, _reason, _provider = self._verify(CULINARY_SCENE, (
            True, 0.90,
            "Visible subject: a bowl of mushroom soup with herbs.",
            {"contains_logo_or_dominant_text": False,
             "scene_context": "food_kitchen"},
        ))
        self.assertTrue(accepted)

    def test_verdict_without_context_fields_still_passes(self):
        # Providers that do not report the context fields leave the
        # gate inert — the round must not break their verdicts.
        accepted, _conf, _reason, _provider = self._verify(MYCELIUM_SCENE, (
            True, 0.90,
            "Visible subject: a branching mycelium network spreading.",
        ))
        self.assertTrue(accepted)

    def test_context_helpers_directly(self):
        self.assertEqual(
            main.context_rejection(
                INVASION_SCENE, {"scene_context": "food_kitchen"}
            ).split(":", 1)[0],
            "context_mismatch",
        )
        self.assertIsNone(
            main.context_rejection(
                CULINARY_SCENE, {"scene_context": "food_kitchen"}
            )
        )
        self.assertIsNone(
            main.context_rejection(
                INVASION_SCENE, {"scene_context": "nature"}
            )
        )
        self.assertIsNone(main.context_rejection(INVASION_SCENE, {}))
        self.assertTrue(main.sentence_is_culinary(CULINARY_SCENE))
        self.assertFalse(main.sentence_is_culinary(INVASION_SCENE))


class FirstSecondSamplingTests(unittest.TestCase):
    def test_sample_set_includes_the_first_second(self):
        stamps = main._vision_sample_timestamps(20.0, frame_count=3)
        self.assertEqual(len(stamps), 3)
        self.assertLessEqual(min(stamps), 1.0)

    def test_short_candidates_keep_natural_samples(self):
        stamps = main._vision_sample_timestamps(2.0, frame_count=3)
        self.assertEqual(len(stamps), 3)
        self.assertTrue(all(0.0 <= stamp <= 2.0 for stamp in stamps))

    def test_sample_count_is_unchanged(self):
        for duration in (5.0, 30.0, 90.0):
            self.assertEqual(
                len(main._vision_sample_timestamps(duration, frame_count=4)),
                4,
            )


if __name__ == "__main__":
    unittest.main()
