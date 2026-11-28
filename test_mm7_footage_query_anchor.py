"""Fallback footage queries must keep the scene's actual subject.

A live run for "Ant colony life cycle" searched generic insect phrases
("insect macro nature", "wild insect crawling on plant"), downloaded 25 beetles,
bees and crickets, and the visual gate correctly rejected every one. The
fallback is meant to broaden the shot, not drop the animal.
"""

import unittest
from unittest.mock import patch

import main


class FootageQueryAnchorTests(unittest.TestCase):
    def test_scene_subject_phrase_keeps_the_subject_and_drops_shot_words(self):
        self.assertEqual(main.scene_subject_phrase("queen ant close up macro"), "queen ant")
        self.assertIn("ant", main.scene_subject_phrase("ant colony entrance wide shot"))

    def test_sparse_pool_fallbacks_keep_the_subject(self):
        queries = main.fallback_visual_queries(["queen ant close up"], "The queen ant lays eggs.")
        self.assertTrue(queries)
        insect_queries = [query for query in queries if "macro" in query or "leaf" in query]
        self.assertTrue(insect_queries)
        for query in insect_queries:
            self.assertIn("ant", query.lower())

    def test_adaptive_retry_keeps_the_subject_in_every_insect_query(self):
        scene = {
            "visual_query": "queen ant close up",
            "narration": "The queen ant lays thousands of eggs inside the colony.",
        }
        queries = main.adaptive_visual_retry_queries(scene, [{"reason": "shows a beetle, not an ant"}])
        self.assertTrue(queries)
        for query in queries:
            self.assertIn("ant", query.lower())

    def test_subject_is_not_required_when_the_scene_has_none(self):
        self.assertEqual(main.scene_subject_phrase(""), "")


class VisualQueryRescueTests(unittest.TestCase):
    """A shot stock libraries do not have must not fail the scene forever.

    The ant run failed because the writer asked for an aerial view of an ant
    mound: nothing in the libraries matches it, so every candidate was rejected
    correctly. One bounded rescue pass re-describes the same narration as shots
    that do exist, and the visual gate still checks the result.
    """

    SCENE = {
        "visual_query": "ant mound aerial view",
        "narration": "Beneath this quiet mound, a colony of workers is already at work.",
    }

    def test_rescue_returns_new_queries_and_drops_the_written_one(self):
        payload = {
            "queries": [
                "ants carrying leaves",
                "ant colony macro",
                "ant colony macro",
                "x" * 200,
            ]
        }
        with patch.object(main, "call_json_with_providers", return_value=(payload, "Groq")):
            queries = main.visual_query_rescue(
                self.SCENE, [{"reason": "no aerial view of a mound"}], ["ant mound aerial view"]
            )
        self.assertEqual(queries, ["ants carrying leaves", "ant colony macro"])

    def test_rescue_is_empty_when_no_provider_answers(self):
        with patch.object(main, "call_json_with_providers", side_effect=RuntimeError("boom")):
            self.assertEqual(main.visual_query_rescue(self.SCENE, [], []), [])

    def test_rescue_ignores_a_malformed_payload(self):
        with patch.object(main, "call_json_with_providers", return_value=({"queries": "ants"}, "Groq")):
            self.assertEqual(main.visual_query_rescue(self.SCENE, [], []), [])


if __name__ == "__main__":
    unittest.main()
