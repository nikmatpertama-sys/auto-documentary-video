"""A verifier that reports no evidence must not decide that footage is wrong.

Every scene of every topic in the production suite was rejected by Cloudflare's
11B vision model with confidence 0.00 and reasons that echoed the prompt
("brief visible evidence and metadata basis"). Twenty-eight candidates were
discarded that way in one scene. Confidence 0.00 is not a mild rejection: it is
the model saying it found nothing, so the route is retired and the next verifier
judges the same candidate.
"""

import unittest
from unittest.mock import patch

import main

FRAMES = [b"\xff\xd8\xff\xd9", b"\xff\xd8\xff\xd9"]
SCENE = {"visual_query": "ants on a leaf", "narration": "Workers carry food home."}


class ZeroEvidenceVerdictTests(unittest.TestCase):
    def setUp(self):
        main.VISION_DISABLED_PROVIDERS.clear()
        main.VISION_PROVIDER_COOLDOWN_UNTIL.clear()
        main.VISION_EMPTY_ANSWERS.clear()

    def tearDown(self):
        main.VISION_DISABLED_PROVIDERS.clear()
        main.VISION_PROVIDER_COOLDOWN_UNTIL.clear()
        main.VISION_EMPTY_ANSWERS.clear()

    def _verify(self, cloudflare_reply, groq_reply):
        calls = []

        def cloudflare(credentials, frames, prompt):
            calls.append("cloudflare")
            return cloudflare_reply

        def groq(provider, api_key, model, frames, prompt, return_json=False):
            calls.append("groq")
            return groq_reply

        with patch.object(main, "CLOUDFLARE_CREDENTIALS", [{"token": "t", "account_id": "a"}]), \
                patch.object(main, "GROQ_KEYS", ["key"]), \
                patch.object(main, "OPENROUTER_KEYS", []), \
                patch.object(main, "GEMINI_KEYS", []), \
                patch.object(main, "_verify_with_cloudflare_vision", side_effect=cloudflare), \
                patch.object(main, "_verify_with_openai_compatible_vision", side_effect=groq):
            result = main.verify_footage_visually(
                None, SCENE, "ants on a leaf", "title: ants", frames_override=FRAMES
            )
        return result, calls

    def test_no_evidence_verdict_moves_to_the_next_verifier(self):
        # A 0.00 answer carries no evidence, so the same candidate is judged by
        # the other verifier instead of being thrown away. Route order depends on
        # quota state, so the test does not assume which one is asked first.
        result, calls = self._verify(
            (True, 0.88, "Macro footage shows ants walking on a green leaf."),
            (False, 0.0, "brief visible evidence and metadata basis"),
        )
        accepted, confidence, reason, provider = result
        self.assertTrue(accepted)
        self.assertAlmostEqual(confidence, 0.88)

    def test_a_real_low_confidence_rejection_still_rejects(self):
        result, calls = self._verify(
            (False, 0.10, "The frames show a beetle, not an ant."),
            (False, 0.05, "Beetle again."),
        )
        accepted, confidence, reason, provider = result
        self.assertFalse(accepted)
        self.assertIn("beetle", reason.lower())

    def test_a_confident_rejection_is_final_and_not_retried(self):
        result, calls = self._verify(
            (False, 0.90, "A city street, no ants at all."),
            (False, 0.90, "A city street, no ants at all."),
        )
        accepted, confidence, reason, provider = result
        self.assertFalse(accepted)
        self.assertEqual(len(calls), 1)
        self.assertIn("city street", reason.lower())


if __name__ == "__main__":
    unittest.main()
