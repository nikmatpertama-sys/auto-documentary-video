"""MM28 Fase A audit fixes: research grounding, draft route quality,
attempt budget, search_visual fallback, revise loop, plan parser.

Production evidence (run Fase A 47295368119 failed; run 47296311442
produced the "jamur parasit" draft, artifact hybrid-documentary-180):

* research.json: the English Wikipedia query was the raw Indonesian
  phrase "jamur parasit" (zero hits); the only articles collected were
  generic (Jamur, Jamur obat, Jamur daging sapi, Mushroom, Medicinal
  uses of fungi, Fistulina hepatica) — no parasitic-specific article, so
  the draft became a generic fungi essay. Research never translated the
  topic and had no subtopic expansion, although the English search for
  the translated topic ranks Cordyceps in its top hits.
* The successful draft came from "Cloudflare AI key pair 1", the weakest
  writing route, because the text router ranks purely by quota health.
* attempts=2 proved fragile (two different contract misses killed run 1).
* Sentences 3 and 8 of the package had search_visual == "" (diagram-only
  intents normalise to empty), leaving Fase B without a visual query.
* Fact-check returned "revise" (5/9 supported, 4 unsupported) and the
  package was handed over without a single targeted revision attempt.

All network and provider traffic is mocked.
"""

import inspect
import unittest
from unittest import mock

import main
import produce
import script as phase_a
import research


# --------------------------------------------------------------------------
# A. Research grounding: translation + subtopic expansion
# --------------------------------------------------------------------------

JAMUR_HITS_ID = [
    {"title": "Jamur", "snippet": "Jamur adalah organisme eukariotik."},
    {"title": "Jamur obat", "snippet": "Jamur yang dipakai sebagai obat."},
    {"title": "Jamur daging sapi", "snippet": "Fistulina hepatica."},
]
JAMUR_HITS_EN_TRANSLATED = [
    {"title": "Fungus", "snippet": "A fungus is a member of the fungi."},
    {
        "title": "Cordyceps",
        "snippet": "Cordyceps is a genus of parasitic fungi that grow "
                   "on insect larvae.",
    },
    {
        "title": "Ophiocordyceps unilateralis",
        "snippet": "A parasitic fungus that infects ants and alters "
                   "their behaviour.",
    },
    {
        "title": "Parasitic plant",
        "snippet": "A plant that derives nutrients from another plant.",
    },
]

EXTRACTS = {
    ("id", "Jamur"): "Jamur adalah organisme eukariotik heterotrof. " * 10,
    ("id", "Jamur obat"): "Jamur obat dipakai dalam pengobatan. " * 10,
    ("id", "Jamur daging sapi"): "Fistulina hepatica tumbuh di pohon. " * 10,
    ("en", "Fungus"): "A fungus is a eukaryotic organism. " * 10,
    ("en", "Cordyceps"): (
        "Cordyceps is a genus of ascomycete fungi. Most Cordyceps species "
        "are parasitic on insects and other arthropods. " * 5
    ),
    ("en", "Ophiocordyceps unilateralis"): (
        "Ophiocordyceps unilateralis is a parasitic fungus that infects "
        "ants. " * 5
    ),
}


def jamur_search(lang, query, limit=12):
    if lang == "en" and query == "parasitic fungi":
        return list(JAMUR_HITS_EN_TRANSLATED)
    if lang == "id":
        return list(JAMUR_HITS_ID)
    return []


def jamur_fetch(lang, title):
    extract = EXTRACTS.get((lang, title))
    if extract is None:
        return None
    return {
        "language": lang,
        "title": title,
        "url": f"https://{lang}.wikipedia.org/wiki/{title}",
        "extract": extract,
        "license": "CC BY-SA 4.0",
    }


def run_jamur_research(translator):
    with mock.patch.object(research, "_search_titles", side_effect=jamur_search), \
            mock.patch.object(research, "_fetch_article", side_effect=jamur_fetch), \
            mock.patch.object(research, "_langlinks", return_value={}), \
            mock.patch.object(
                research, "gather_web_topic_evidence",
                return_value={"brief": "", "sources": [], "warnings": []},
            ):
        return research.research_topic(
            "jamur parasit", pause_seconds=0, translator=translator
        )


class TranslatedResearchTests(unittest.TestCase):
    def test_translated_topic_reaches_specific_articles(self):
        data = run_jamur_research(lambda topic: "parasitic fungi")
        titles = {a["title"] for a in data["articles"]}
        # The generic base is still there...
        self.assertIn("Jamur", titles)
        # ...but the specific parasitic articles now join it.
        self.assertIn("Cordyceps", titles)
        specific = [
            a for a in data["articles"]
            if a["title"] in ("Cordyceps", "Ophiocordyceps unilateralis")
        ]
        self.assertTrue(specific, data["articles"])
        self.assertTrue(
            all(a["via"] == "expansion" for a in specific), specific
        )
        self.assertEqual(data["topic_en"], "parasitic fungi")

    def test_english_is_never_queried_with_the_raw_indonesian_phrase(self):
        data = run_jamur_research(lambda topic: "parasitic fungi")
        en_queries = [
            d["query"] for d in data["search_diagnostics"]
            if d["language"] == "en"
        ]
        self.assertIn("parasitic fungi", en_queries)
        self.assertNotIn("jamur parasit", en_queries)

    def test_off_topic_snippet_hit_is_not_expanded(self):
        data = run_jamur_research(lambda topic: "parasitic fungi")
        titles = {a["title"] for a in data["articles"]}
        # "Parasitic plant" shares a word but its snippet does not cover
        # both topic terms, so the expansion gate keeps it out.
        self.assertNotIn("Parasitic plant", titles)

    def test_without_translator_behaviour_is_the_old_one(self):
        data = run_jamur_research(None)
        titles = {a["title"] for a in data["articles"]}
        self.assertNotIn("Cordyceps", titles)
        self.assertEqual(data["topic_en"], "")

    def test_failing_translator_degrades_to_the_old_behaviour(self):
        def broken(topic):
            raise RuntimeError("provider down")

        data = run_jamur_research(broken)
        titles = {a["title"] for a in data["articles"]}
        self.assertIn("Jamur", titles)
        self.assertNotIn("Cordyceps", titles)
        self.assertTrue(
            any("translation failed" in w for w in data["warnings"]),
            data["warnings"],
        )

    def test_translator_wrapper_uses_the_text_provider_path(self):
        with mock.patch.object(
            phase_a.main, "call_text_with_providers",
            return_value=("parasitic fungi\n", "MockProvider"),
        ) as call:
            result = phase_a.translate_topic_to_english("jamur parasit")
        self.assertEqual(result, "parasitic fungi")
        self.assertEqual(call.call_args.kwargs.get("label"),
                         "MM28 topic translation")

    def test_translator_wrapper_swallows_provider_failure(self):
        with mock.patch.object(
            phase_a.main, "call_text_with_providers",
            side_effect=RuntimeError("all routes down"),
        ):
            self.assertEqual(
                phase_a.translate_topic_to_english("jamur parasit"), ""
            )


class ExpansionGateTests(unittest.TestCase):
    def test_term_matches_tolerates_one_letter_drift(self):
        tokens = {"fungu", "parasitic"}
        self.assertTrue(research._text_covers_terms(
            "a parasitic fungus", ["parasitic", "fungi"]
        ))
        self.assertTrue(research._term_matches("fungi", tokens))
        self.assertFalse(research._text_covers_terms(
            "a parasitic plant", ["parasitic", "fungi"]
        ))
        self.assertFalse(research._term_matches("ant", {"anchor"}))


GOOD_ANSWER = """DOCUMENTARY TITLE:
Zombie Ants

DOCUMENTARY SCRIPT:
What if a fungus could steer an ant like a puppet? [**WAH**: The fungus orders the ant to climb, bite down, and die on cue.]

Cordyceps spores drift on the wind until they land on a single ant. The spores slip inside and begin growing through its body.

[**UMUM**: Inside the ant, the fungus spreads as a network of threads called mycelium.] It feeds on the body but leaves the muscles working.

After about three weeks, the fungus reaches the ant's brain. It floods the body with chemicals that rewrite behaviour.

The ant leaves its colony and climbs a plant stem. It locks its jaws onto a leaf vein at noon.

But the strangest part is not the killing itself. It is what the fungus does with the body next.

The dead ant becomes a launch pad. [**WAH**: A stalk erupts from its head and rains spores for weeks onto the forest floor below.]

So one dead ant can doom an entire colony below it. What would you like to discover next? Let us know in the comments!

WORD COUNT:
175

MOOD:
mysterious

VISUAL PLAN:
1. Ant walking on a forest floor
2. Diagram of spores inside an ant body
3. Fungus threads growing inside an insect body
4. Ant climbing a plant stem
5. Ant biting into a leaf vein
6. Dead ant hanging from a leaf
7. Fungus stalk erupting from an ant head
8. Ant colony on the forest floor, berbagi klip dengan paragraf sebelumnya

SOURCES & REFERENCES:
1. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
2. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
3. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
4. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
5. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
6. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
7. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
8. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
"""

NO_CLAIMS = {"claims": [], "non_factual": [], "provider": "mock", "error": None}


def generate_with_answers(answers, **kwargs):
    """Run generate_script_package against scripted provider answers."""
    calls = {"count": 0, "prompts": [], "prefer": None}

    def fake_call(prompt, label="", prefer=()):
        calls["count"] += 1
        calls["prompts"].append(prompt)
        calls["prefer"] = prefer
        index = min(calls["count"] - 1, len(answers) - 1)
        return answers[index], "MockProvider"

    with mock.patch.object(phase_a.main, "call_text_with_providers", fake_call), \
            mock.patch.object(phase_a.main, "analyse_script_claims",
                              return_value=dict(NO_CLAIMS)):
        package = phase_a.generate_script_package(
            "jamur parasit", {"brief": "brief"}, **kwargs
        )
    return package, calls


# --------------------------------------------------------------------------
# B. Draft route preference
# --------------------------------------------------------------------------

class DraftRoutePreferenceTests(unittest.TestCase):
    def test_generate_asks_for_the_writing_routes_first(self):
        _package, calls = generate_with_answers([GOOD_ANSWER], attempts=2)
        self.assertEqual(calls["prefer"], phase_a.DRAFT_ROUTE_PREFERENCE)
        self.assertLess(
            calls["prefer"].index("OpenRouter"), len(calls["prefer"])
        )
        self.assertNotIn("Cloudflare", calls["prefer"])

    def test_text_helper_forwards_preference_to_the_router(self):
        captured = {}

        def fake_router(prompt, label, raw_text=False, prefer=()):
            captured.update(raw_text=raw_text, prefer=prefer)
            return "TEXT", "MockProvider"

        with mock.patch.object(main, "_call_with_providers", fake_router):
            result = main.call_text_with_providers(
                "p", "label", prefer=("OpenRouter", "Groq")
            )
        self.assertEqual(result, ("TEXT", "MockProvider"))
        self.assertIs(captured["raw_text"], True)
        self.assertEqual(captured["prefer"], ("OpenRouter", "Groq"))

    def _two_route_call(self, groq_side_effect, prefer):
        from quota_router import QuotaAwareRouter

        with mock.patch.object(main, "GROQ_KEYS", ["groq-key"]), \
                mock.patch.object(main, "OPENROUTER_KEYS", []), \
                mock.patch.object(main, "GEMINI_KEYS", []), \
                mock.patch.object(
                    main, "CLOUDFLARE_CREDENTIALS",
                    [{"token": "cf-token", "account_id": "cf-acct"}],
                ), \
                mock.patch.object(main, "QUOTA_ROUTER", QuotaAwareRouter()), \
                mock.patch.object(
                    main, "call_openai_compatible",
                    side_effect=groq_side_effect,
                ), \
                mock.patch.object(
                    main, "call_cloudflare_chat", return_value="CF TEXT"
                ):
            return main.call_text_with_providers(
                "prompt", "unit test", prefer=prefer
            )

    def test_preferred_family_wins_over_quota_ranking(self):
        def groq_ok(provider, api_key, model, prompt, raw_text=False):
            return "GROQ TEXT"

        result, provider = self._two_route_call(groq_ok, prefer=("Groq",))
        self.assertEqual((result, provider), ("GROQ TEXT", "Groq key 1"))

    def test_preference_falls_back_when_the_tier_fails(self):
        def groq_down(provider, api_key, model, prompt, raw_text=False):
            raise RuntimeError("groq unavailable")

        result, provider = self._two_route_call(groq_down, prefer=("Groq",))
        self.assertEqual(
            (result, provider), ("CF TEXT", "Cloudflare AI key pair 1")
        )


# --------------------------------------------------------------------------
# C. Attempt budget: three by default
# --------------------------------------------------------------------------

class AttemptBudgetTests(unittest.TestCase):
    def test_defaults_are_three(self):
        self.assertEqual(
            inspect.signature(
                phase_a.generate_script_package
            ).parameters["attempts"].default,
            3,
        )
        self.assertEqual(
            inspect.signature(
                phase_a.run_script_phase
            ).parameters["attempts"].default,
            3,
        )

    def test_third_attempt_can_still_save_the_draft(self):
        bad = GOOD_ANSWER.replace("mysterious", "spooky")
        package, calls = generate_with_answers([bad, bad, GOOD_ANSWER])
        self.assertEqual(calls["count"], 3)
        self.assertEqual(package["attempt"], 3)


# --------------------------------------------------------------------------
# D. search_visual fallback: a sentence with an intent never queries ""
# --------------------------------------------------------------------------

class SearchVisualFallbackTests(unittest.TestCase):
    def test_diagram_intent_falls_back_to_narration_words(self):
        package = phase_a.parse_script_package(GOOD_ANSWER)
        record = next(
            r for r in package["sentences"] if "Diagram" in r["visual"]
        )
        self.assertIn("Diagram", record["visual"])
        # The pure normaliser still returns "" for a diagram (MM26
        # contract); the package-level query must not be empty.
        self.assertEqual(
            phase_a.normalize_search_visual(record["visual"]), ""
        )
        self.assertTrue(record["search_visual"])
        self.assertIn("cordyceps", record["search_visual"])
        self.assertIn("spores", record["search_visual"])

    def test_search_visual_for_direct(self):
        self.assertEqual(
            phase_a.search_visual_for("Diagram of a fungus life cycle",
                                      "Fungi spread by releasing spores."),
            "fungi spread releasing spores",
        )
        self.assertEqual(phase_a.search_visual_for("", "Anything."), "")
        self.assertEqual(
            phase_a.search_visual_for("Diagram only", "", topic="jamur parasit"),
            "jamur parasit",
        )

    def test_produce_recompute_also_falls_back(self):
        package = {
            "title": "Zombie Ants",
            "mood": "mysterious",
            "topic": "jamur parasit",
            "sentences": [{
                "number": 1,
                "sentence": "Cordyceps spores infect an ant and grow "
                            "inside its body.",
                "source_name": "Example",
                "source_url": "https://example.org",
                "visual": "Diagram of spores inside an ant body",
                "share_with_previous": False,
            }],
            "fact_check": {"status": "pass"},
        }
        groups = produce.group_sentences(
            ["Cordyceps spores infect an ant and grow inside its body."],
            package,
        )
        self.assertTrue(groups[0]["search_visual"])
        self.assertIn("cordyceps", groups[0]["search_visual"])


# --------------------------------------------------------------------------
# F. Visual-plan list parsing (MM29 format; was MM28's per-sentence plan
# hardening — the list entries are now one intent per paragraph)
# --------------------------------------------------------------------------

BOLD_PLAN_ANSWER = """DOCUMENTARY TITLE:
Zombie Ants

DOCUMENTARY SCRIPT:
What if a fungus could steer an ant like a puppet?

**Cordyceps spores infect an ant and grow inside its body.**

What would you like to discover next? Let us know in the comments!

WORD COUNT:
33

MOOD:
mysterious

VISUAL PLAN:
**1.** Ant walking on a forest floor
**2.** Fungus growing from
an ant body
**3.** Ant on a leaf, berbagi klip dengan paragraf sebelumnya

SOURCES & REFERENCES:
1. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
2. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
3. Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
"""


class PlanParserHardeningTests(unittest.TestCase):
    def test_bold_numbered_entries_keep_their_visual_and_source(self):
        package = phase_a.parse_script_package(BOLD_PLAN_ANSWER)
        first, second = package["sentences"][0], package["sentences"][1]
        self.assertEqual(first["visual"], "Ant walking on a forest floor")
        self.assertEqual(
            first["source_url"], "https://en.wikipedia.org/wiki/Cordyceps"
        )
        self.assertEqual(second["visual"], "Fungus growing from an ant body")
        self.assertEqual(phase_a.validate_script_package(package), [])

    def test_wrapped_entry_continues_on_the_next_line(self):
        package = phase_a.parse_script_package(BOLD_PLAN_ANSWER)
        self.assertEqual(
            package["paragraphs"][1]["visual"], "Fungus growing from an ant body"
        )
        self.assertTrue(package["paragraphs"][2]["sentence_numbers"])
        self.assertTrue(
            package["sentences"][-1]["share_with_previous"]
        )


# --------------------------------------------------------------------------
# E. "revise" earns one targeted regeneration, then stays non-blocking
# --------------------------------------------------------------------------

def fact_check_sequence(verdicts):
    """A fact_check_package stand-in returning scripted overall verdicts."""
    state = {"calls": 0}

    def fake_fact_check(package, research_data):
        state["calls"] += 1
        overall = verdicts[min(state["calls"] - 1, len(verdicts) - 1)]
        if overall == "revise":
            record = {
                "overall": "revise", "checked": 2, "supported": 1,
                "unsupported": 1, "contradicted": 0, "provider": "mock",
                "per_sentence": {"2": {"verdict": "unsupported", "claims": [{
                    "claim": "Cordyceps spores infect an ant and grow "
                             "inside its body.",
                    "verdict": "unsupported",
                    "evidence": "not in the material",
                }]}},
            }
        elif overall == "fail":
            record = {
                "overall": "fail", "checked": 2, "supported": 1,
                "unsupported": 0, "contradicted": 1, "provider": "mock",
                "per_sentence": {"2": {"verdict": "contradicted", "claims": [{
                    "claim": "Cordyceps spores infect an ant and grow "
                             "inside its body.",
                    "verdict": "contradicted",
                    "evidence": "the material says otherwise",
                }]}},
            }
        else:
            record = {
                "overall": "pass", "checked": 2, "supported": 2,
                "unsupported": 0, "contradicted": 0, "provider": "mock",
                "per_sentence": {},
            }
        package["fact_check"] = record
        return record

    return fake_fact_check, state


def generate_with_fact_checks(verdicts, **kwargs):
    calls = {"count": 0, "prompts": []}

    def fake_call(prompt, label="", prefer=()):
        calls["count"] += 1
        calls["prompts"].append(prompt)
        return GOOD_ANSWER, "MockProvider"

    fake_fc, fc_state = fact_check_sequence(verdicts)
    with mock.patch.object(phase_a.main, "call_text_with_providers", fake_call), \
            mock.patch.object(phase_a, "fact_check_package", fake_fc):
        package = phase_a.generate_script_package(
            "jamur parasit", {"brief": "brief"}, **kwargs
        )
    return package, calls, fc_state


class ReviseLoopTests(unittest.TestCase):
    def test_revise_triggers_one_targeted_regeneration(self):
        package, calls, _fc = generate_with_fact_checks(["revise", "pass"])
        self.assertEqual(calls["count"], 2)
        self.assertEqual(package["fact_check"]["overall"], "pass")
        self.assertEqual(package["attempt"], 2)
        # The regeneration prompt names the unsupported claim.
        self.assertIn("could not support", calls["prompts"][1])
        self.assertIn("Cordyceps spores infect an ant", calls["prompts"][1])

    def test_still_revised_after_one_regen_is_handed_over(self):
        package, calls, _fc = generate_with_fact_checks(
            ["revise", "revise", "revise"]
        )
        # Exactly one regeneration: the third attempt never happens, and
        # the revised draft goes to the human checkpoint instead of dying.
        self.assertEqual(calls["count"], 2)
        self.assertEqual(package["fact_check"]["overall"], "revise")

    def test_contradicted_still_fails_after_the_budget(self):
        with self.assertRaises(RuntimeError):
            generate_with_fact_checks(["fail", "fail", "fail"])


if __name__ == "__main__":
    unittest.main()
