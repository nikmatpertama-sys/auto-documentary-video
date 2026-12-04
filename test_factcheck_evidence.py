"""Tests for claim-targeted evidence retrieval.

Every topic in the production suite stopped at fact-checking with
"could not support N claim(s) after 2 repair attempts" for claims that are
plainly documented facts (ant larvae and pupae, for example). The verifier was
only ever shown one fixed summary of the topic; rewriting the script was the
only follow-up. These tests pin the added step: find the passage that discusses
the rejected claim, re-verify against it, and never invent evidence when
nothing is found.
"""

import json
import unittest
from unittest.mock import patch

import main
import research


ARTICLE = {
    "language": "en",
    "title": "Ant",
    "url": "https://en.wikipedia.org/wiki/Ant",
    "extract": (
        "Ants are eusocial insects of the family Formicidae.\n\n"
        "The life cycle begins when the queen lays eggs. Eggs hatch into larvae, "
        "which are fed by workers until they pupate.\n\n"
        "Colonies can be very large."
    ),
}


class ClaimEvidenceRetrievalTests(unittest.TestCase):
    def test_claim_terms_drop_stopwords_and_keep_the_subject(self):
        terms = research.claim_search_terms(
            "Eggs hatch into larvae, which are fed by sterile workers until they spin a cocoon."
        )
        self.assertIn("larvae", terms)
        self.assertIn("cocoon", terms)
        for stopword in ("which", "into", "until", "they"):
            self.assertNotIn(stopword, terms)

    def test_retrieval_returns_the_passage_that_discusses_the_claim(self):
        with patch.object(research, "_search_titles", return_value=[{"title": "Ant", "snippet": "insect"}]), \
                patch.object(research, "rank_search_hits", return_value=[(0.9, 1, {"title": "Ant", "snippet": ""})]), \
                patch.object(research, "_fetch_article", return_value=dict(ARTICLE)), \
                patch.object(research, "_sleep"):
            result = research.gather_claim_evidence(["Eggs hatch into larvae which pupate."])
        self.assertIn("larvae", result["brief"])
        self.assertIn("https://en.wikipedia.org/wiki/Ant", result["brief"])
        self.assertEqual(len(result["articles"]), 1)
        self.assertEqual(result["queries"][0], "hatch larvae pupate")

    def test_retrieval_reports_honestly_when_nothing_is_found(self):
        with patch.object(research, "_search_titles", return_value=[]), patch.object(research, "_sleep"):
            result = research.gather_claim_evidence(["Ants build towers on Mars."])
        self.assertEqual(result["brief"], "")
        self.assertTrue(result["warnings"])
        self.assertIn("no passage found", result["warnings"][0])

    def test_query_is_anchored_to_the_topic(self):
        variants = research.claim_query_variants(["hatch", "larvae", "pupate"], topic_terms=["ant", "colony"])
        self.assertEqual(variants[0], "ant colony hatch larvae pupate")

    def test_off_topic_article_is_not_used_as_evidence(self):
        maggot = {
            "language": "en",
            "title": "Maggot",
            "url": "https://en.wikipedia.org/wiki/Maggot",
            "extract": "A maggot is the larva of a fly; the larva will pupate after feeding.",
        }
        with patch.object(research, "_search_titles", return_value=[{"title": "Maggot", "snippet": "larva"}]), \
                patch.object(research, "rank_search_hits", return_value=[(0.9, 1, {"title": "Maggot", "snippet": "larva"})]), \
                patch.object(research, "_fetch_article", return_value=maggot), \
                patch.object(research, "_sleep"):
            result = research.gather_claim_evidence(
                ["Larvae pupate after feeding."], topic_terms=["ant", "colony"]
            )
        self.assertEqual(result["brief"], "")
        self.assertIn("ignored off-topic source", " ".join(result["warnings"]))

    def test_passages_without_term_overlap_are_not_used_as_evidence(self):
        article = dict(ARTICLE, extract="The weather was mild.\n\nThe river ran north.")
        with patch.object(research, "_search_titles", return_value=[{"title": "Ant", "snippet": ""}]), \
                patch.object(research, "rank_search_hits", return_value=[(0.9, 1, {"title": "Ant", "snippet": ""})]), \
                patch.object(research, "_fetch_article", return_value=article), \
                patch.object(research, "_sleep"):
            result = research.gather_claim_evidence(["Eggs hatch into larvae which pupate."])
        self.assertEqual(result["brief"], "")


def _analysis(claims):
    return {
        "claims": list(claims),
        "non_factual": [],
        "source": "semantic:mock",
        "provider": "mock",
        "coverage": {"script_sentences": len(claims), "coverage": 1.0, "uncovered_sentences": []},
        "skipped_sentences": [],
        "error": None,
    }


UNSUPPORTED = {
    "claims": [
        {"claim": "Ants live in soil.", "verdict": "supported", "evidence": "quote from source"},
        {"claim": "Eggs hatch into larvae.", "verdict": "unsupported", "evidence": "not in brief"},
        {"claim": "Workers feed the brood.", "verdict": "supported", "evidence": "quote from source"},
    ],
    "supported": 2, "unsupported": 1, "contradicted": 0, "overall": "revise", "sourced_supports": 2,
}
SUPPORTED = {
    "claims": [
        {"claim": "Ants live in soil.", "verdict": "supported", "evidence": "quote from source"},
        {"claim": "Eggs hatch into larvae.", "verdict": "supported", "evidence": "Eggs hatch into larvae"},
        {"claim": "Workers feed the brood.", "verdict": "supported", "evidence": "quote from source"},
    ],
    "supported": 3, "unsupported": 0, "contradicted": 0, "overall": "pass", "sourced_supports": 3,
}


class FactCheckRetrievalWiringTests(unittest.TestCase):
    def test_rejected_claim_is_reverified_against_retrieved_evidence(self):
        research_data = {"brief": "Ants are insects.", "topic_language": "en", "articles": []}
        verification = {}
        claims = [item["claim"] for item in UNSUPPORTED["claims"]]
        with patch.object(main, "analyse_script_claims", return_value=_analysis(claims)), \
                patch.object(main, "_verify_claims", side_effect=[dict(UNSUPPORTED), dict(SUPPORTED)]), \
                patch.object(main.research_module, "gather_claim_evidence",
                             return_value={"brief": "[en] Ant (url)\nEggs hatch into larvae.",
                                           "articles": [ARTICLE], "queries": ["eggs hatch larvae"],
                                           "warnings": [], "characters": 40}):
            result = main.fact_check_plan({"script": "x", "scenes": []}, research_data, max_repairs=0)
        self.assertEqual(result["overall"], "pass")
        self.assertIn("Eggs hatch into larvae", research_data["brief"])
        self.assertEqual(len(research_data["articles"]), 1)
        self.assertIn("evidence_retrieval", result)

    def test_no_retrieved_evidence_keeps_the_run_blocked(self):
        research_data = {"brief": "Ants are insects.", "topic_language": "en", "articles": []}
        with patch.object(main, "analyse_script_claims",
                          return_value=_analysis([c["claim"] for c in UNSUPPORTED["claims"]])), \
                patch.object(main, "_verify_claims", return_value=dict(UNSUPPORTED)), \
                patch.object(main.research_module, "gather_claim_evidence",
                             return_value={"brief": "", "articles": [], "queries": [], "warnings": []}), \
                patch.object(main.research_module, "write_research_files"):
            with self.assertRaisesRegex(RuntimeError, "not safe to narrate"):
                main.fact_check_plan({"script": "x", "scenes": []}, research_data, max_repairs=0)

    def test_failed_report_keeps_the_rejected_claim(self):
        captured = {}
        with patch.object(main.research_module, "write_research_files",
                          side_effect=lambda research_data, payload: captured.update(payload)):
            with self.assertRaises(RuntimeError):
                main._fail_fact_check(
                    {}, "unsupported", "boom",
                    {"source": "semantic:mock", "coverage": {}}, dict(UNSUPPORTED),
                )
        self.assertEqual(captured["unsupported"], 1)
        self.assertEqual(captured["rejected_claims"][0]["claim"], "Eggs hatch into larvae.")
        self.assertEqual(len(captured["claims"]), 3)


class UnsupportedSentencePruningTests(unittest.TestCase):
    """A repair model can keep an unsupported sentence; it must not be narrated.

    The Amazon canopy run stopped after two repair attempts because one popular
    "40-75% of species" figure was not in the research material. Deleting that
    sentence is stricter than narrating it, so the pipeline prunes and re-checks
    instead of aborting the whole render.
    """

    PLAN = {
        "title": "Above the Emerald Sea",
        "hook": "What secrets hide in the canopy?",
        "script": "",
        "scenes": [
            {
                "narration": (
                    "From above, the forest forms a continuous roof of leaves. "
                    "Scientists estimate that between forty and seventy-five percent "
                    "of all terrestrial species call rainforests home. Moisture "
                    "collects under that roof."
                )
            },
            {
                "narration": (
                    "Epiphytes grow on the branches of the tallest trees. "
                    "Follow for more documentaries like this, and tell us in the "
                    "comments what you would explore next."
                )
            },
        ],
    }
    UNSUPPORTED = [{
        "claim": (
            "Scientists estimate that between forty and seventy-five percent of "
            "all terrestrial species call rainforests home."
        ),
        "verdict": "unsupported",
        "evidence": "The supplied source material does not contain this figure.",
    }]

    def test_only_the_unsupported_sentence_is_removed(self):
        plan = json.loads(json.dumps(self.PLAN))
        removed = main.prune_unsupported_sentences(plan, self.UNSUPPORTED)
        self.assertEqual(len(removed), 1)
        self.assertIn("forty and seventy-five", removed[0])
        first = plan["scenes"][0]["narration"]
        self.assertIn("the forest forms a continuous roof of leaves", first)
        self.assertIn("Moisture collects under that roof", first)
        self.assertNotIn("forty", first)
        self.assertIn(
            "Follow for more documentaries like this",
            plan["scenes"][1]["narration"],
        )

    def test_a_condensed_claim_removes_the_sentence_it_came_from(self):
        # The verifier paraphrases the sentence it read, so an exact substring
        # test misses it and the unsupported claim stays in the narration.
        plan = {
            "script": "",
            "scenes": [{
                "narration": (
                    "On January 12, 2020, Taal erupted and ash fell over "
                    "Calabarzon and Metro Manila. Farms were buried under ash."
                )
            }],
        }
        removed = main.prune_unsupported_sentences(plan, [{
            "claim": (
                "On January 12, 2020, the volcano erupted, spewing ashes over "
                "Calabarzon, Metro Manila"
            ),
            "verdict": "unsupported",
        }])
        self.assertEqual(len(removed), 1)
        self.assertIn("January", removed[0])
        self.assertNotIn("January", plan["scenes"][0]["narration"])
        self.assertIn("Farms were buried", plan["scenes"][0]["narration"])

    def test_nothing_is_removed_when_the_claim_is_not_in_the_narration(self):
        plan = json.loads(json.dumps(self.PLAN))
        removed = main.prune_unsupported_sentences(
            plan, [{"claim": "Volcanoes erupt diamonds every Tuesday.", "verdict": "unsupported"}]
        )
        self.assertEqual(removed, [])
        self.assertEqual(
            plan["scenes"][0]["narration"], self.PLAN["scenes"][0]["narration"]
        )

    def test_a_scene_is_never_left_with_empty_narration(self):
        plan = {
            "script": "",
            "scenes": [{"narration": "Only one claim here about ants."}],
        }
        removed = main.prune_unsupported_sentences(
            plan, [{"claim": "Only one claim here about ants.", "verdict": "unsupported"}]
        )
        self.assertEqual(removed, [])
        self.assertEqual(plan["scenes"][0]["narration"], "Only one claim here about ants.")

    def test_a_scene_that_only_speaks_an_unsupported_claim_is_dropped(self):
        plan = {
            "script": "",
            "scenes": [
                {"narration": "Workers tend the larvae in the dark chambers."},
                {"narration": "The queen stores sperm for years after one flight."},
                {"narration": "Colonies defend a territory around the nest entrance."},
                {"narration": "Some species raid the nests of their neighbours."},
                {
                    "narration": (
                        "The colony's story is a testament to the evolution of "
                        "cooperation, and its legacy continues to inspire us today."
                    )
                },
            ],
        }
        removed = main.prune_unsupported_sentences(plan, [{
            "claim": (
                "The colony's story is a testament to the evolution of cooperation, "
                "and its legacy continues to inspire us today."
            ),
            "verdict": "unsupported",
        }])
        self.assertEqual(len(removed), 1)
        self.assertEqual(len(plan["scenes"]), 4)
        self.assertNotIn("testament", plan["scenes"][-1]["narration"])

    def test_the_scene_is_kept_when_dropping_it_would_break_the_minimum(self):
        plan = {
            "script": "",
            "scenes": [
                {"narration": "Workers tend the larvae in the dark chambers."},
                {
                    "narration": (
                        "The colony's story is a testament to the evolution of "
                        "cooperation."
                    )
                },
            ],
        }
        removed = main.prune_unsupported_sentences(plan, [{
            "claim": "The colony's story is a testament to the evolution of cooperation.",
            "verdict": "unsupported",
        }])
        self.assertEqual(removed, [])
        self.assertEqual(len(plan["scenes"]), 2)


class PlaylistCloserIsNotAClaimTests(unittest.TestCase):
    """A run failed because the verifier was asked to support our own CTA name.

    The closing invitation names the channel playlist *The Bigger Picture in 1
    Minute*. No research source contains that name, so it was returned as an
    unsupported claim twice and the whole render aborted. The invitation is not
    a statement about the world and must never enter fact checking.
    """

    SCRIPT = (
        "Ants live in colonies. The queen lays eggs that hatch into larvae. "
        "Check out our playlist The Bigger Picture in 1 Minute for the next story."
    )

    def test_playlist_sentence_is_classified_as_non_factual(self):
        payload = {
            "claims": [
                {"claim": "Ants live in colonies.", "kind": "behaviour"},
                {"claim": "The queen lays eggs that hatch into larvae.", "kind": "cause"},
                {
                    "claim": (
                        "Check out our playlist The Bigger Picture in 1 Minute "
                        "for the next story."
                    ),
                    "kind": "other",
                },
            ],
            "non_factual": [],
        }
        with patch.object(main, "call_json_with_providers",
                          return_value=(payload, "mock")):
            analysis = main.analyse_script_claims(self.SCRIPT)
        self.assertEqual(len(analysis["claims"]), 2)
        self.assertIn(
            "Check out our playlist The Bigger Picture in 1 Minute for the next story.",
            analysis["non_factual"],
        )
        self.assertTrue(any(
            "The Bigger Picture" in item for item in analysis["non_factual"]
        ))

    def test_heuristic_path_also_skips_the_playlist(self):
        with patch.object(main, "call_json_with_providers",
                          side_effect=RuntimeError("no provider")):
            analysis = main.analyse_script_claims(self.SCRIPT)
        self.assertFalse(any(
            "Bigger Picture" in claim for claim in analysis["claims"]
        ))


class ClaimsAbsentFromTheScriptTests(unittest.TestCase):
    """An invented extractor sentence must not block a run it is not in.

    Pruning can only delete sentences the narration contains, so a claim the
    extractor invented survived every repair and failed the run over text that
    is never spoken.
    """

    def test_invented_sentence_is_not_verified(self):
        payload = {
            "claims": [
                {"claim": "Ants live in colonies.", "kind": "behaviour"},
                {"claim": "Ants build towers on Mars.", "kind": "behaviour"},
            ],
            "non_factual": [],
        }
        with patch.object(main, "call_json_with_providers",
                          return_value=(payload, "mock")):
            analysis = main.analyse_script_claims(
                "Ants live in colonies. Workers feed the brood."
            )
        self.assertIn("Ants live in colonies.", analysis["claims"])
        self.assertNotIn("Ants build towers on Mars.", analysis["claims"])
        self.assertIn("Workers feed the brood.", analysis["claims"])

    def test_a_verbatim_claim_is_kept(self):
        script = "Workers feed the brood until they pupate. The queen lays eggs."
        payload = {
            "claims": [
                {"claim": "Workers feed the brood until they pupate.", "kind": "cause"},
                {"claim": "The queen lays eggs.", "kind": "behaviour"},
            ],
            "non_factual": [],
        }
        with patch.object(main, "call_json_with_providers",
                          return_value=(payload, "mock")):
            analysis = main.analyse_script_claims(script)
        self.assertEqual(len(analysis["claims"]), 2)


class ContradictedClaimTests(unittest.TestCase):
    """A contradicted claim is wrong, so dropping it is the only honest route.

    One real run aborted because the queen was described as the only fertile
    female while the source says a colony may have one or more egg-laying
    queens. The repair model kept the wording, and the run shipped nothing.
    """

    NARRATION = [
        "Ant colonies are eusocial and communal.",
        "Colonies may have one or more egg-laying queens.",
        "Workers feed the brood as the larvae grow.",
        "Winged alates take to the air in a nuptial flight.",
        "After mating, queens shed their wings and found a new nest.",
        "At its heart is the queen, the sole fertile female who lays eggs.",
    ]
    CONTRADICTED = "At its heart is the queen, the sole fertile female who lays eggs."

    def test_the_contradicted_scene_is_dropped_instead_of_ending_the_run(self):
        plan = {
            "title": "Inside an Ant Colony",
            "hook": "What if a colony is one animal?",
            "script": " ".join(self.NARRATION),
            "scenes": [{"narration": text} for text in self.NARRATION],
        }

        def fake_json(prompt, label):
            if "fact-checking editor" in prompt:
                return ({
                    "claims": [{"claim": text, "kind": "other"} for text in self.NARRATION],
                    "non_factual": [],
                }, "mock")
            raise RuntimeError("no provider")

        def fake_verify(script, claims, research_data, label="fact check"):
            items = []
            for claim in claims:
                if "sole fertile" in claim:
                    items.append({
                        "claim": claim,
                        "verdict": "contradicted",
                        "evidence": "Colonies may have one or more egg-laying queens.",
                    })
                else:
                    items.append({"claim": claim, "verdict": "supported", "evidence": "source"})
            contradicted = sum(1 for item in items if item["verdict"] == "contradicted")
            unsupported = sum(1 for item in items if item["verdict"] == "unsupported")
            return {
                "claims": items,
                "supported": len(items) - contradicted - unsupported,
                "unsupported": unsupported,
                "contradicted": contradicted,
                "overall": "revise" if (contradicted or unsupported) else "pass",
                "sourced_supports": len(items) - contradicted - unsupported,
            }

        with patch.object(main, "call_json_with_providers", side_effect=fake_json), \
             patch.object(main, "_verify_claims", side_effect=fake_verify), \
             patch.object(
                 main.research_module, "gather_claim_evidence",
                 return_value={"brief": "", "articles": [], "queries": [], "warnings": []},
             ), \
             patch.object(main.research_module, "write_research_files"):
            result = main.fact_check_plan(
                plan, {"brief": "", "articles": [], "topic_terms": []}
            )

        self.assertEqual(result["overall"], "pass")
        self.assertNotIn(self.CONTRADICTED, plan["script"])
        self.assertEqual(len(plan["scenes"]), 5)
        self.assertTrue(main.script_cta.ends_with_cta(plan["script"]))


class SceneNarrationPunctuationTests(unittest.TestCase):
    """A repair reply without a closing mark broke the scene-to-sentence map.

    The script is the scenes joined with spaces, so a scene that does not end a
    sentence merges with the next one and validation rejects the whole plan with
    "not an exact consecutive passage from the script". Two repair attempts
    failed that way and the run aborted.
    """

    def test_narration_missing_a_closing_mark_is_accepted(self):
        narrations = [
            "Ants live in colonies.",
            "The queen lays eggs that hatch into larvae",
            "Workers feed the brood.",
            "The colony grows through the season.",
        ]
        plan = {
            "title": "Ant colony life cycle",
            "hook": "What if a colony thinks?",
            "script": " ".join(narrations),
            "scenes": [
                {"narration": text,
                 "visual_query": "ant colony soil",
                 "visual_queries": ["ant colony"],
                 "source_label": "Ant",
                 "source_url": "https://en.wikipedia.org/wiki/Ant"}
                for text in narrations
            ],
        }
        validated = main.validate_plan_candidate(plan)
        self.assertTrue(
            validated["scenes"][1]["narration"].endswith("larvae.")
        )
        self.assertEqual(len(validated["scenes"]), 4)


class SceneSentenceMapFallbackTests(unittest.TestCase):
    """One unmatchable scene must not reject an otherwise ready plan.

    A repair reply can re-punctuate a line the map then cannot find verbatim.
    That used to end the run with "not an exact consecutive passage from the
    script" even though the plan itself was usable.
    """

    def test_a_scene_that_differs_from_the_script_is_mapped_by_its_sentences(self):
        plan = {
            "script": (
                "Ants live in colonies. The queen lays eggs. "
                "Workers feed the brood. The colony grows."
            ),
            "scenes": [
                {"narration": "Ants live in colonies."},
                {"narration": "The queen lays eggs underground."},
                {"narration": "Workers feed the brood."},
                {"narration": "The colony grows."},
            ],
        }
        with patch("builtins.print"):
            main.assign_scene_sentence_ranges(plan)
        self.assertEqual(
            [(scene["sentence_start"], scene["sentence_end"]) for scene in plan["scenes"]],
            [(0, 0), (1, 1), (2, 2), (3, 3)],
        )

    def test_a_normal_plan_still_maps_exactly(self):
        narrations = [
            "Ants live in colonies and build nests under stones.",
            "The queen lays eggs and the workers feed the brood.",
        ]
        plan = {
            "script": " ".join(narrations),
            "scenes": [{"narration": text} for text in narrations],
        }
        main.assign_scene_sentence_ranges(plan)
        self.assertEqual(plan["scenes"][0]["sentence_start"], 0)
        self.assertEqual(plan["scenes"][1]["sentence_start"], 1)


if __name__ == "__main__":
    unittest.main()
