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


if __name__ == "__main__":
    unittest.main()
