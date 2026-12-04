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
import mm20_produce as produce
import mm20_script as phase_a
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
What if a fungus could steer an ant like a puppet? **Cordyceps spores infect an ant and grow inside its body.** **<u>The fungus forces the ant to climb a plant stem before it dies.</u>** What would you like to discover next? Let us know in the comments!

WORD COUNT:
41

MOOD:
mysterious

SOURCES & REFERENCES:
- Kalimat 2: Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
- Kalimat 3: Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)

SENTENCE & VISUAL PLAN:
1. What if a fungus could steer an ant like a puppet?
   Sumber: Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
   Visual: Ant walking on a forest floor
2. Cordyceps spores infect an ant and grow inside its body.
   Sumber: Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
   Visual: Diagram of spores inside an ant body
3. The fungus forces the ant to climb a plant stem before it dies.
   Sumber: Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
   Visual: Ant gripping a plant stem
4. What would you like to discover next? Let us know in the comments!
   Sumber: Wikipedia — Cordyceps (https://en.wikipedia.org/wiki/Cordyceps)
   Visual: Ant on a leaf, berbagi klip dengan kalimat sebelumnya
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


if __name__ == "__main__":
    unittest.main()
