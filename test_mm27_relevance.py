"""MM27 regression tests: relevance round 2 + the YouTube CC source.

User verdict after watching the MM26 film (run 47282810606): the
metrics said 100% moving footage, yet much of it still did not match
the spoken sentence. Round 2 attacks the two remaining causes:

* 2a — vision verification judged candidates against the visual query
  alone. Fase B verdicts are now judged against the group's full
  narration sentence(s): the verifier must name the visible subject,
  and a match that is only true at topic level is a rejection.
* 2b — the first PASS used to win the group. Fase B now verifies up to
  a capped number of candidates per group and keeps the
  highest-confidence PASS (early stop only at >= 0.90).

The YouTube CC source tests live in test_mm27_youtube_cc.py.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main

FRAMES = [b"\xff\xd8\xff\xd9", b"\xff\xd8\xff\xd9"]
MM20_SCENE = {
    "visual_query": "jellyfish tentacles stinging cells",
    "narration": "Their tentacles carry a neurotoxin that can sting.",
    "mm20_sentence_numbers": [5],
}


class SentenceLevelVerificationTests(unittest.TestCase):
    """2a: sentence-level judging in verify_footage_visually."""

    def setUp(self):
        main.VISION_DISABLED_PROVIDERS.clear()
        main.VISION_PROVIDER_COOLDOWN_UNTIL.clear()
        main.VISION_EMPTY_ANSWERS.clear()

    tearDown = setUp

    def _verify(self, scene, reply):
        prompts = []

        def groq(provider, api_key, model, frames, prompt, return_json=False):
            prompts.append(prompt)
            return reply

        with patch.object(main, "GROQ_KEYS", ["key"]), \
                patch.object(main, "OPENROUTER_KEYS", []), \
                patch.object(main, "GEMINI_KEYS", []), \
                patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
                patch.object(
                    main, "_verify_with_openai_compatible_vision",
                    side_effect=groq,
                ):
            result = main.verify_footage_visually(
                None, scene, scene["visual_query"], "title: jellyfish",
                frames_override=FRAMES,
            )
        return result, prompts

    def test_topic_level_only_pass_is_rejected_for_a_specific_sentence(self):
        result, _prompts = self._verify(MM20_SCENE, (
            True, 0.90,
            "topic-level only: a distant generic jellyfish drifts in "
            "blue water; no tentacles or stinging detail is visible.",
        ))
        accepted, _confidence, reason, _provider = result
        self.assertFalse(accepted)
        self.assertIn("topic_level_only", reason)

    def test_prompt_carries_the_sentence_judging_block(self):
        _result, prompts = self._verify(MM20_SCENE, (
            True, 0.95,
            "Visible subject: jellyfish tentacles trailing in frame.",
        ))
        self.assertTrue(prompts)
        prompt = prompts[0]
        self.assertIn("SENTENCE-LEVEL JUDGING", prompt)
        self.assertIn("neurotoxin", prompt)
        self.assertIn("visible_subject", prompt)
        self.assertIn("topic-level only", prompt)

    def test_monolith_scene_gets_no_sentence_block_and_no_gate(self):
        scene = {
            "visual_query": "ants on a leaf",
            "narration": "Workers carry food home.",
        }
        result, prompts = self._verify(scene, (
            True, 0.90, "topic-level only: generic greenery.",
        ))
        accepted, _confidence, _reason, _provider = result
        # The marker means nothing outside Fase B: the general verdict
        # stands and the prompt carries no sentence-level block.
        self.assertTrue(accepted)
        self.assertNotIn("SENTENCE-LEVEL JUDGING", prompts[0])

    def test_pure_helpers(self):
        self.assertEqual(
            main.sentence_level_prompt_block({"narration": "x"}), ""
        )
        block = main.sentence_level_prompt_block(MM20_SCENE)
        self.assertIn("Their tentacles carry a neurotoxin", block)
        self.assertIsNone(
            main.topic_level_only_rejection(
                {"narration": "x"}, "topic-level only: generic."
            )
        )
        self.assertIsNotNone(
            main.topic_level_only_rejection(
                MM20_SCENE, "topic-level only: generic."
            )
        )
        self.assertIsNone(
            main.topic_level_only_rejection(
                MM20_SCENE, "Visible subject: stinging tentacles."
            )
        )


def _best_of_world(confidences_by_call):
    """A one-scene Fase B world whose candidates all pass vision.

    Returns (scene, verify_calls) where verify_calls records the
    candidate id of each verification in call order.
    """
    # Spread over three sources: the discovery balancer keeps at most
    # DISCOVERY_BALANCE_PER_SOURCE candidates per source in the ranked
    # list, so a single-source world would truncate the pool to 3.
    sources = [
        ("Internet Archive", "CC0"),
        ("Wikimedia Commons", "CC BY 4.0"),
        ("NASA", "NASA media usage guidelines"),
    ]
    hits = []
    for index in range(1, 7):
        cid = f"b{index}"
        source, license_name = sources[(index - 1) % len(sources)]
        text = f"jellyfish tentacles stinging cells drift {cid}"
        hits.append({
            "source": source,
            "id": cid,
            "url": f"https://example.invalid/{cid}.mp4",
            "title": text,
            "metadata": text,
            "tags": text,
            "width": 720,
            "height": 1280,
            "duration": 12,
            "page_url": f"https://example.org/details/{cid}",
            "creator": "Test",
            "license": license_name,
        })
    verify_calls = []

    def fake_search(query):
        return [dict(hit) for hit in hits]

    def fake_download(url, dest, source=None, max_bytes=None):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"x" * 60000)

    def fake_verify(video_path, scene_arg, query, metadata):
        cid = metadata.rsplit(" ", 1)[-1].strip()
        verify_calls.append(cid)
        confidence = confidences_by_call[
            min(len(verify_calls), len(confidences_by_call)) - 1
        ]
        return (
            True, confidence,
            f"Visible subject: jellyfish tentacles ({cid}).",
            "TestVision",
        )

    scene = {
        "visual_query": "jellyfish tentacles stinging cells",
        "narration": "Their tentacles carry a neurotoxin that can sting.",
        "mm20_sentence_numbers": [5],
    }
    return scene, fake_search, fake_download, fake_verify, verify_calls


class BestOfSelectionTests(unittest.TestCase):
    """2b: best-of verified selection per Fase B group."""

    def _run(self, confidences_by_call):
        scene, fake_search, fake_download, fake_verify, calls = (
            _best_of_world(confidences_by_call)
        )
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            try:
                os.chdir(root)
                with patch.object(main, "OUT", root / "output"), \
                        patch.object(main, "FOOT", root / "output" / "footage"), \
                        patch.object(main, "CACHE", root / ".api-cache"), \
                        patch.object(main, "GROQ_KEYS", ["unit-test-key"]), \
                        patch.object(main, "VISION_REQUIRED", True), \
                        patch.object(
                            main, "search_all_footage_sources",
                            side_effect=fake_search,
                        ), \
                        patch.object(
                            main, "download_stream", side_effect=fake_download
                        ), \
                        patch.object(main, "ffprobe_video_info", return_value={
                            "width": 720, "height": 1280,
                            "aspect_ratio": 9 / 16,
                        }), \
                        patch.object(
                            main, "verify_footage_visually",
                            side_effect=fake_verify,
                        ):
                    main.fetch_footage({"scenes": [scene]})
            finally:
                os.chdir(original_cwd)
        return scene, calls

    def test_best_of_picks_the_highest_confidence_not_the_first_pass(self):
        # Call order confidences: 0.75, 0.88, 0.80, 0.85 — all below the
        # early-stop bar, so the group cap (4) ends the search and the
        # SECOND verified candidate (0.88) must win, not the first.
        scene, calls = self._run([0.75, 0.88, 0.80, 0.85, 0.99, 0.99])
        self.assertEqual(len(calls), 4)
        audit = scene["footage_best_of"]
        self.assertEqual(audit["verified_candidates"], 4)
        self.assertEqual(audit["limit"], main.MM20_BEST_OF_CANDIDATE_LIMIT)
        self.assertEqual(len(audit["passes"]), 4)
        self.assertAlmostEqual(audit["chosen_confidence"], 0.88)
        self.assertTrue(
            scene["selected_footage_url"].endswith(f"/{calls[1]}")
        )
        self.assertFalse(
            scene["selected_footage_url"].endswith(f"/{calls[0]}")
        )

    def test_candidate_cap_is_enforced(self):
        # Six candidates would pass below 0.90; exactly the cap may be
        # verified for the group.
        _scene, calls = self._run([0.75, 0.76, 0.77, 0.78, 0.79, 0.80])
        self.assertEqual(len(calls), main.MM20_BEST_OF_CANDIDATE_LIMIT)

    def test_high_confidence_pass_stops_the_search_early(self):
        scene, calls = self._run([0.75, 0.93, 0.80, 0.85])
        self.assertEqual(len(calls), 2)
        self.assertAlmostEqual(
            scene["footage_best_of"]["chosen_confidence"], 0.93
        )
        self.assertTrue(
            scene["selected_footage_url"].endswith(f"/{calls[1]}")
        )


