"""MM15 tests: a diversified research brief, lexicon-independent entity
detection, and a timeline gate that can actually fail.

* The scriptwriter's brief was Wikipedia-only even after MM14 diversified
  the rejected-claim evidence. ``research_topic`` now appends labelled
  non-Wikipedia web passages and records them under ``web_sources``; the
  Wikipedia article list and its credits are untouched, and a failing web
  pass degrades to the Wikipedia-only brief.
* ``detect_entities`` ran its capitalised-phrase fallback only when the
  hand-written lexicon matched nothing at all. Unknown proper nouns now
  supplement lexicon matches, so unlisted people, places and machines get
  their own visual need next to the known subjects.
* An internally inconsistent timeline was a QC warning. It is a critical
  check now: a film whose scenes gap or overrun its own timeline fails QC.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import footage_queries
import qc
import research
import timeline as timeline_module


class WebTopicEvidenceTests(unittest.TestCase):
    def test_topic_passages_are_collected_with_sources(self):
        pages = [{"title": "Ants of the forest", "url": "https://example.org/ants"}]
        text = (
            "Ants live in colonies with a queen. "
            "Worker ants carry food back to the colony nest."
        )
        with mock.patch.object(
            research, "_web_search_pages", return_value=pages
        ), mock.patch.object(research, "_fetch_page_text", return_value=text):
            result = research.gather_web_topic_evidence(
                "ant colony", ["ant", "colony"], pause_seconds=0
            )
        self.assertIn("Ants live in colonies", result["brief"])
        self.assertEqual(
            result["sources"],
            [{"title": "Ants of the forest", "url": "https://example.org/ants"}],
        )

    def test_unrelated_page_contributes_nothing(self):
        pages = [{"title": "Pasta recipes", "url": "https://example.org/food"}]
        with mock.patch.object(
            research, "_web_search_pages", return_value=pages
        ), mock.patch.object(
            research, "_fetch_page_text",
            return_value="Boil the pasta in salted water for nine minutes.",
        ):
            result = research.gather_web_topic_evidence(
                "ant colony", ["ant", "colony"], pause_seconds=0
            )
        self.assertEqual(result["brief"], "")
        self.assertEqual(result["sources"], [])


class ResearchTopicWebIntegrationTests(unittest.TestCase):
    def run_topic(self, web_evidence):
        def fake_search(lang, topic, limit=12):
            return [{"title": "Semut", "snippet": "serangga eusosial"}] if lang == "id" else []

        def fake_fetch(lang, title):
            return {
                "language": lang,
                "title": title,
                "url": f"https://{lang}.wikipedia.org/wiki/{title}",
                "extract": "Ants are eusocial insects of the family Formicidae. " * 20,
                "license": "CC BY-SA 4.0",
            }

        with mock.patch.object(research, "_search_titles", side_effect=fake_search), \
                mock.patch.object(research, "_fetch_article", side_effect=fake_fetch), \
                mock.patch.object(research, "_langlinks", return_value={}), \
                mock.patch.object(
                    research, "gather_web_topic_evidence", return_value=web_evidence
                ):
            return research.research_topic("siklus kehidupan semut", pause_seconds=0)

    def test_web_section_joins_the_brief_without_touching_articles(self):
        data = self.run_topic({
            "brief": "[web] Ant facts (https://example.org/ants)\nAnts live in colonies.",
            "sources": [{"title": "Ant facts", "url": "https://example.org/ants"}],
            "warnings": [],
        })
        self.assertIn("ADDITIONAL WEB SOURCES (non-Wikipedia)", data["brief"])
        self.assertEqual(data["web_sources"][0]["url"], "https://example.org/ants")
        self.assertTrue(all("wikipedia" in a["url"] for a in data["articles"]))

    def test_empty_web_pass_keeps_the_wikipedia_brief(self):
        data = self.run_topic({"brief": "", "sources": [], "warnings": []})
        self.assertNotIn("ADDITIONAL WEB SOURCES", data["brief"])
        self.assertEqual(data["web_sources"], [])
        self.assertTrue(data["brief"])


class EntitySupplementTests(unittest.TestCase):
    def test_unknown_proper_noun_supplements_a_lexicon_match(self):
        found = footage_queries.detect_entities(
            "Nikola Tesla worked with George Westinghouse on alternating current."
        )
        canonicals = {entry["canonical"] for entry in found}
        self.assertIn("nikola tesla", canonicals)
        self.assertIn("george westinghouse", canonicals)
        supplement = next(
            entry for entry in found if entry["canonical"] == "george westinghouse"
        )
        self.assertIn("position", supplement)

    def test_sentence_start_stopwords_are_not_entities(self):
        found = footage_queries.detect_entities(
            "The colony grows. The queen lays eggs deep inside the nest."
        )
        canonicals = {entry["canonical"] for entry in found}
        self.assertNotIn("the", canonicals)
        self.assertNotIn("the colony", canonicals)
        self.assertNotIn("the queen", canonicals)


HAS_FFMPEG = shutil.which("ffmpeg") is not None
CTA = "Check out our playlist The Bigger Picture in 1 Minute for the next story."
CAPTIONS = """[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.20,0:00:01.80,Default,,0,0,0,,In 1990 the colony held 20 percent.
Dialogue: 0,0:00:02.00,0:00:03.80,Default,,0,0,0,,Then the pump moved the water.
"""


def encode(path, *, duration=4.0):
    command = [
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=1080x1920:rate=30:duration={}".format(duration),
        "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=44100:duration={}".format(duration),
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", "-g", "30", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return Path(path)


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg is required for the final QC review")
class TimelineGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.captions = self.root / "captions.ass"
        self.captions.write_text(CAPTIONS, encoding="utf-8")
        self.clip = encode(self.root / "documentary.mp4")
        scene = {
            "media_file": str(self.clip),
            "license_info": {"status": "confirmed"},
            "visual_verification": {"status": "approved", "confidence": 0.9},
        }
        self.plan = {
            "script": "In 1990 the colony held 20 percent. " + CTA,
            "scenes": [dict(scene) for _ in range(5)],
        }

    def test_inconsistent_timeline_fails_qc(self):
        # Scene 2 starts at 5s although scene 1 ends at 4s: a real gap.
        spans = [(0.0, 4.0, 4.0), (5.0, 9.0, 4.0), (9.0, 13.0, 4.0),
                 (13.0, 17.0, 4.0), (17.0, 21.0, 4.0)]
        timeline = timeline_module.build_timeline(
            self.plan, spans, [], 21.0,
            captions_path=str(self.captions), output_dir=str(self.root),
        )
        self.assertTrue(timeline_module.validate_timeline(timeline))
        with mock.patch.object(qc, "MIN_DURATION", 3.0):
            with self.assertRaises(RuntimeError) as context:
                qc.run_qc(
                    str(self.clip), self.plan, 4.0, str(self.captions),
                    timeline=timeline, output_dir=str(self.root),
                    sample_interval=1.0,
                )
        self.assertIn("timeline_is_consistent", str(context.exception))


if __name__ == "__main__":
    unittest.main()
