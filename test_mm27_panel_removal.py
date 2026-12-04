"""MM27 regression tests: the 3-panel stack is GONE from production.

User verdict after watching the MM26 film (run 47282810606): the stack
felt like a downgrade, not an upgrade — remove the feature entirely.
These tests pin the removal: no panel machinery remains in the
production modules, a stale MM25-era ``mm20_panels`` spec on a scene is
ignored (landscape groups get the normal full-frame edit), and neither
the MM20 gates nor the QC report mention panels any more.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import editor
import main
import mm20_produce as produce
import qc


def fake_info(width=1280, height=720, duration=30.0):
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "window": (0.0, duration),
        "segments": [(0.0, duration)],
    }


class PanelMachineryRemovedTests(unittest.TestCase):
    def test_production_modules_expose_no_panel_api(self):
        self.assertFalse(hasattr(editor, "render_panel_shot"))
        self.assertFalse(hasattr(editor, "panel_shot_filter"))
        self.assertFalse(hasattr(editor, "panel_geometry"))
        self.assertFalse(hasattr(produce, "assign_panel_layouts"))
        self.assertFalse(hasattr(produce, "_panel_donor_verifier"))
        self.assertFalse(hasattr(qc, "panel_active_duplicate_ratio"))
        self.assertFalse(hasattr(qc, "panel_windows_for_qc"))

    def test_stale_panel_spec_is_ignored_by_the_edit_engine(self):
        # A plan written by the MM25/MM26 code may still carry an
        # mm20_panels spec; the edit engine must plan the ordinary
        # full-frame footage shots and never a panel_layout shot.
        plan = {"scenes": [{
            "narration": "One. Two.",
            "media_file": "a.mp4",
            "visual_type": "footage",
            "mm20_panels": {
                "clips": [
                    {"source": "a.mp4", "in_point": 1.0,
                     "freeze_point": 2.0, "speed": 1.0, "crop_bias": 0.5},
                    {"source": "b.mp4", "in_point": 0.0,
                     "freeze_point": 1.0, "speed": 1.0, "crop_bias": 0.5},
                    {"source": "c.mp4", "in_point": 3.0,
                     "freeze_point": 4.0, "speed": 1.0, "crop_bias": 0.5},
                ],
                "windows": [
                    {"start": 0.0, "end": 4.0, "panel": 0},
                    {"start": 4.0, "end": 8.0, "panel": 1},
                ],
            },
        }]}
        result = editor.plan_shots(
            plan, [(0.0, 8.0, 8.0)], probe=lambda path: fake_info()
        )
        self.assertTrue(result["shots"])
        self.assertTrue(
            all(shot["kind"] == "footage" for shot in result["shots"])
        )
        self.assertNotEqual(result["scene_rows"][0].get("layout"), "panels")

    def test_gates_have_no_panel_coverage_check(self):
        scene = {
            "narration": "n",
            "media_file": "a.mp4",
            "visual_type": "footage",
            "mm20_sentence_numbers": [1],
            "source_video_dimensions": {"width": 1280, "height": 720},
            "visual_verification": {"status": "approved"},
        }
        plan = {"scenes": [scene], "mm20": {"sentence_count": 1},
                "chapters": []}
        gates = produce.mm20_quality_gates(plan, "")
        names = [c["check"] for c in gates["checks"]]
        self.assertNotIn("mm20_panel_layout_coverage", names)
        self.assertNotIn("panel_layout_groups", gates["summary"])
        self.assertNotIn("landscape_groups", gates["summary"])


HAS_FFMPEG = shutil.which("ffmpeg") is not None
CTA = "Check out our playlist The Bigger Picture in 1 Minute for the next story."
CAPTIONS = """[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.20,0:00:01.80,Default,,0,0,0,,In 1990 the colony held 20 percent.
Dialogue: 0,0:00:02.00,0:00:03.80,Default,,0,0,0,,Then the pump moved the water.
"""


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg is required for the QC report")
class QcReportHasNoPanelMetricTests(unittest.TestCase):
    def test_run_qc_report_carries_no_panel_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = root / "documentary.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                 "testsrc2=size=1080x1920:rate=30:duration=4",
                 "-f", "lavfi", "-i",
                 "sine=frequency=440:sample_rate=44100:duration=4",
                 "-c:a", "aac", "-shortest", "-c:v", "libx264",
                 "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "30",
                 str(clip)],
                check=True, capture_output=True,
            )
            captions = root / "captions.ass"
            captions.write_text(CAPTIONS, encoding="utf-8")
            scene = {
                "media_file": str(clip),
                "license_info": {"status": "confirmed"},
                "visual_verification": {"status": "approved"},
                "mm20_panels": {"clips": [{}, {}, {}], "windows": []},
            }
            plan = {
                "script": "In 1990 the colony held 20 percent. " + CTA,
                "scenes": [dict(scene) for _ in range(5)],
            }
            report = qc.run_qc(
                str(clip), plan, 4.0, str(captions),
                output_dir=str(root), sample_interval=1.0,
                min_duration=3.0,
            )
        self.assertNotIn(
            "panel_active_duplicate_ratio", report["frame_review"]
        )
        names = [c["check"] for c in report["checks"]]
        self.assertNotIn("picture_changes_on_active_panels", names)


if __name__ == "__main__":
    unittest.main()
