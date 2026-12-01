"""MM14 tests: diversified fact-check evidence, entity-first footage queries,
and vision-confidence reporting in QC.

Three MM13 audit findings are pinned here:

* Fact-check evidence came from one source family (Wikipedia). When Wikipedia
  had no passage for a rejected claim, the claim could never be supported.
  ``research.gather_web_claim_evidence`` now retrieves passages from the open
  web with Wikipedia hosts deliberately excluded.
* An action need's representative search query was a generic stock phrase
  ("construction site workers") because the templates were listed before the
  subject-anchored query and only the first query of a need is searched in
  the first wave. The anchored query now leads.
* QC reported nothing about how strongly approved footage was verified. The
  report now carries mean/min vision confidence, and an approval without a
  numeric confidence is a warning.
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


class WebSearchParsingTests(unittest.TestCase):
    def test_ddg_results_decode_and_exclude_wikipedia(self):
        html = """
        <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FAnt&amp;rut=x">Ant - Wikipedia</a>
        <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fants&amp;rut=y">Ants of the forest</a>
        """
        response = mock.Mock(text=html, headers={})
        response.raise_for_status = mock.Mock()
        with mock.patch.object(research.requests, "get", return_value=response):
            pages = research._web_search_pages("ants carry leaves")
        self.assertEqual([page["url"] for page in pages], ["https://example.org/ants"])
        self.assertEqual(pages[0]["title"], "Ants of the forest")

    def test_fetch_page_text_strips_scripts_and_tags(self):
        response = mock.Mock(
            text="<html><head><style>.a{}</style><script>var x=1;</script></head>"
                 "<body><p>Ants carry leaves.</p></body></html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        response.raise_for_status = mock.Mock()
        with mock.patch.object(research.requests, "get", return_value=response):
            text = research._fetch_page_text("https://example.org/ants")
        self.assertIn("Ants carry leaves.", text)
        self.assertNotIn("var x", text)


class WebClaimEvidenceTests(unittest.TestCase):
    CLAIM = "Ants carry leaves back to the nest."

    def gather(self, pages, texts):
        with mock.patch.object(
            research, "_web_search_pages", return_value=pages
        ), mock.patch.object(
            research, "_fetch_page_text", side_effect=lambda url: texts[url]
        ):
            # topic_terms arrive stemmed from research.topic_terms in the
            # real pipeline ("Ants" -> "ant"); mirror that here.
            return research.gather_web_claim_evidence(
                [self.CLAIM], pause_seconds=0, topic_terms=["ant"]
            )

    def test_web_passage_becomes_evidence_with_its_url(self):
        pages = [{"title": "Ants of the forest", "url": "https://example.org/ants"}]
        texts = {
            "https://example.org/ants":
                "Ants carry leaves back to the nest every day. "
                "The colony depends on this supply of leaves."
        }
        result = self.gather(pages, texts)
        self.assertIn("Ants carry leaves", result["brief"])
        self.assertEqual(result["articles"][0]["language"], "web")
        self.assertEqual(result["articles"][0]["url"], "https://example.org/ants")

    def test_off_topic_page_is_rejected(self):
        pages = [{"title": "Cooking recipes", "url": "https://example.org/food"}]
        texts = {
            "https://example.org/food":
                "Ants carry leaves back to the nest is a phrase cooks never use. "
                "Boil the pasta for nine minutes instead."
        }
        result = self.gather(pages, texts)
        self.assertEqual(result["brief"], "")
        self.assertEqual(result["articles"], [])


class ActionNeedQueryTests(unittest.TestCase):
    def test_subject_anchored_query_leads_the_action_need(self):
        need = footage_queries._action_need("leafcutter ant", "build")
        self.assertEqual(need["queries"][0], "leafcutter ant build")
        self.assertIn("construction site workers", need["queries"])

    def test_first_wave_representative_is_the_anchored_query(self):
        plan = {"needs": [footage_queries._action_need("leafcutter ant", "build")]}
        entries = footage_queries.queries_from_visual_plan(plan, limit=4)
        self.assertEqual(entries[0]["query"], "leafcutter ant build")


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
class VisionConfidenceReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.captions = self.root / "captions.ass"
        self.captions.write_text(CAPTIONS, encoding="utf-8")
        self.clip = encode(self.root / "documentary.mp4")

    def run_qc(self, verification):
        scene = {
            "media_file": str(self.clip),
            "license_info": {"status": "confirmed"},
            "visual_verification": verification,
        }
        plan = {
            "script": "In 1990 the colony held 20 percent. " + CTA,
            "scenes": [dict(scene) for _ in range(5)],
        }
        with mock.patch.object(qc, "MIN_DURATION", 3.0):
            return qc.run_qc(
                str(self.clip), plan, 4.0, str(self.captions),
                output_dir=str(self.root), sample_interval=1.0,
            )

    def test_confidence_statistics_are_reported(self):
        report = self.run_qc({"status": "approved", "confidence": 0.9})
        stats = report["quality"]["vision_confidence"]
        self.assertEqual(stats["verified_scenes"], 5)
        self.assertEqual(stats["mean"], 0.9)
        self.assertEqual(stats["min"], 0.9)
        checks = {item["check"]: item["status"] for item in report["checks"]}
        self.assertEqual(checks["visual_verification_confidence_recorded"], "pass")

    def test_approval_without_confidence_warns(self):
        report = self.run_qc({"status": "approved"})
        checks = {item["check"]: item["status"] for item in report["checks"]}
        self.assertEqual(checks["visual_verification_confidence_recorded"], "warn")
        self.assertIsNone(report["quality"]["vision_confidence"]["mean"])
        self.assertEqual(report["quality_status"], "degraded")


if __name__ == "__main__":
    unittest.main()
