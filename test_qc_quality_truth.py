"""MM13 tests: QC must report footage quality truthfully.

Before MM13 a footage scene whose visual-verification or licence record was
missing entirely was counted as neither unverified nor unconfirmed, so the
QC report called the film a clean pass. A run could therefore succeed while
its footage had never been verified at all. These tests pin the corrected
behaviour: a missing record is a warning, and any warning makes the report's
quality_status "degraded" instead of "pass" (delivery itself is unchanged:
warnings still do not raise, matching the pipeline's degraded-delivery
policy).
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import qc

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
class QualityTruthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.captions = self.root / "captions.ass"
        self.captions.write_text(CAPTIONS, encoding="utf-8")
        self.clip = encode(self.root / "documentary.mp4")

    def plan(self, scene):
        return {
            "script": "In 1990 the colony held 20 percent. " + CTA,
            "scenes": [dict(scene) for _ in range(5)],
        }

    def run_qc(self, plan):
        with mock.patch.object(qc, "MIN_DURATION", 3.0):
            return qc.run_qc(
                str(self.clip),
                plan,
                4.0,
                str(self.captions),
                output_dir=str(self.root),
                sample_interval=1.0,
            )

    def checks(self, report):
        return {item["check"]: item["status"] for item in report["checks"]}

    def test_missing_verification_record_is_unverified_not_silent(self):
        scene = {
            "media_file": str(self.clip),
            "license_info": {"status": "confirmed"},
        }
        report = self.run_qc(self.plan(scene))
        self.assertEqual(self.checks(report)["footage_visually_verified"], "warn")
        self.assertEqual(report["quality"]["unverified_scenes"], [1, 2, 3, 4, 5])
        self.assertEqual(report["quality_status"], "degraded")
        # Warnings must not turn into a hard failure: delivery policy is
        # unchanged, only the reporting is truthful.
        self.assertEqual(report["status"], "pass")

    def test_missing_licence_record_is_unconfirmed_not_silent(self):
        scene = {
            "media_file": str(self.clip),
            "visual_verification": {"status": "approved"},
        }
        report = self.run_qc(self.plan(scene))
        self.assertEqual(self.checks(report)["footage_licences_confirmed"], "warn")
        self.assertEqual(report["quality"]["unconfirmed_licence_scenes"], [1, 2, 3, 4, 5])
        self.assertEqual(report["quality_status"], "degraded")

    def test_fully_verified_film_reports_a_clean_quality_pass(self):
        scene = {
            "media_file": str(self.clip),
            "license_info": {"status": "confirmed"},
            "visual_verification": {"status": "approved"},
        }
        report = self.run_qc(self.plan(scene))
        self.assertEqual(self.checks(report)["footage_visually_verified"], "pass")
        self.assertEqual(self.checks(report)["footage_licences_confirmed"], "pass")
        self.assertEqual(report["quality"]["unverified_scenes"], [])
        self.assertEqual(report["quality"]["unconfirmed_licence_scenes"], [])
        self.assertNotIn("footage_visually_verified", report["quality"]["warn_checks"])
        self.assertNotIn("footage_licences_confirmed", report["quality"]["warn_checks"])

    def test_unverified_status_still_warns(self):
        scene = {
            "media_file": str(self.clip),
            "license_info": {"status": "confirmed"},
            "visual_verification": {"status": "unverified"},
        }
        report = self.run_qc(self.plan(scene))
        self.assertEqual(self.checks(report)["footage_visually_verified"], "warn")
        self.assertEqual(report["quality_status"], "degraded")


if __name__ == "__main__":
    unittest.main()
