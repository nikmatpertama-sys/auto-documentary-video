"""MM24 regression tests: final QC must not re-impose the 70s floor on Fase B.

Production evidence (run 47198500313, 2026-12-04): after MM23 let the
52.37s jellyfish video render, qc.run_qc failed it with
"duration_minimum_70s (52.37s (minimum 70s))" — the only failing check.
qc.run_qc therefore accepts the same explicit min_duration override the
render path got in MM23 (mirroring its closing_cta_text precedent), and
Fase B passes MM20_MIN_VIDEO_DURATION. The monolith default stays 70s
and the check name stays "duration_minimum_70s" at that default.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import mm20_produce as produce
import qc

HAS_FFMPEG = shutil.which("ffmpeg") is not None
CTA = "Check out our playlist The Bigger Picture in 1 Minute for the next story."
CAPTIONS = """[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.20,0:00:01.80,Default,,0,0,0,,In 1990 the colony held 20 percent.
Dialogue: 0,0:00:02.00,0:00:03.80,Default,,0,0,0,,Then the pump moved the water.
"""


def encode(path, duration=4.0):
    command = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i",
        f"testsrc2=size=1080x1920:rate=30:duration={duration}",
        "-f", "lavfi", "-i",
        f"sine=frequency=440:sample_rate=44100:duration={duration}",
        "-c:a", "aac", "-shortest",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-g", "30", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return Path(path)


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg is required for the final QC review")
class QcDurationFloorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.captions = self.root / "captions.ass"
        self.captions.write_text(CAPTIONS, encoding="utf-8")
        self.clip = encode(self.root / "documentary.mp4")

    def plan(self):
        scene = {
            "media_file": str(self.clip),
            "license_info": {"status": "confirmed"},
            "visual_verification": {"status": "approved"},
        }
        return {
            "script": "In 1990 the colony held 20 percent. " + CTA,
            "scenes": [dict(scene) for _ in range(5)],
        }

    def call_qc(self, **kwargs):
        return qc.run_qc(
            str(self.clip), self.plan(), 4.0, str(self.captions),
            output_dir=str(self.root), sample_interval=1.0, **kwargs,
        )

    def test_default_floor_still_fails_short_video(self):
        with self.assertRaises(RuntimeError) as caught:
            self.call_qc()
        self.assertIn("duration_minimum_70s", str(caught.exception))

    def test_faseb_floor_passes_and_names_the_check_after_the_floor(self):
        report = self.call_qc(min_duration=3.0)
        checks = {item["check"]: item["status"] for item in report["checks"]}
        self.assertEqual(checks.get("duration_minimum_3s"), "pass")

    def test_faseb_constant_below_its_floor_still_fails(self):
        with self.assertRaises(RuntimeError) as caught:
            self.call_qc(min_duration=produce.MM20_MIN_VIDEO_DURATION)
        self.assertIn("duration_minimum_20s", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
