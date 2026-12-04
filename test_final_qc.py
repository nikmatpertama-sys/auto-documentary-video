"""Tahap 4 tests: contact-sheet frame review and final QC gates."""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import code_visuals
import qc
import timeline as timeline_module

HAS_FFMPEG = shutil.which("ffmpeg") is not None
CTA = "Check out our playlist The Bigger Picture in 1 Minute for the next story."
CAPTIONS = """[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.20,0:00:01.80,Default,,0,0,0,,In 1990 the colony held 20 percent.
Dialogue: 0,0:00:02.00,0:00:03.80,Default,,0,0,0,,Then the pump moved the water.
"""
DOCUMENTATION = {
    "visual_type": "mechanism",
    "purpose": "Explain the pump because no clip was available.",
    "data_source": {"kind": "narration"},
    "rendering_params": {"width": 1080, "height": 1920, "fps": 30, "duration": 2.0, "seed": 1},
    "generator": {"module": "code_visuals", "component_version": "1.0.0"},
    "timing": {"start": 0.0, "end": 2.0, "duration": 2.0},
    "component_version": "1.0.0",
    "illustrative": True,
    "disclosure": "Illustrative visual - not archive footage",
}


def encode(path, *, duration=4.0, black=False, with_audio=True, fps=30):
    source = (
        "color=c=black:s=1080x1920:r={fps}:d={duration}".format(fps=fps, duration=duration)
        if black else
        "testsrc2=size=1080x1920:rate={fps}:duration={duration}".format(fps=fps, duration=duration)
    )
    command = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", source]
    if with_audio:
        command += [
            "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=44100:duration={}".format(duration),
            "-c:a", "aac", "-shortest",
        ]
    command += [
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-g", "30", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return Path(path)


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg is required for the final QC review")
class FrameReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.captions = self.root / "captions.ass"
        self.captions.write_text(CAPTIONS, encoding="utf-8")
        self.clip = encode(self.root / "documentary.mp4")

    def plan(self, **scene_extra):
        scene = {
            "media_file": str(self.clip),
            "license_info": {"status": "confirmed"},
            "visual_verification": {"status": "approved"},
        }
        scene.update(scene_extra)
        return {
            "script": "In 1990 the colony held 20 percent. " + CTA,
            "scenes": [dict(scene) for _ in range(5)],
        }

    def run_qc(self, plan, video=None, **kwargs):
        with mock.patch.object(qc, "MIN_DURATION", 3.0):
            return qc.run_qc(
                str(video or self.clip),
                plan,
                4.0,
                str(self.captions),
                output_dir=str(self.root),
                sample_interval=1.0,
                **kwargs,
            )

    def test_review_builds_a_contact_sheet_and_key_frames(self):
        report = self.run_qc(self.plan())
        review = report["frame_review"]
        self.assertGreaterEqual(review["samples"], 4)
        self.assertTrue(Path(review["contact_sheet"]).is_file())
        self.assertTrue(Path(review["key_frame_sheet"]).is_file())
        self.assertTrue(review["key_timestamps"])
        self.assertEqual(review["dark_frames"], [])

    def test_report_carries_the_new_visual_audio_and_technical_checks(self):
        report = self.run_qc(self.plan())
        checks = {item["check"]: item["status"] for item in report["checks"]}
        for name in (
            "no_black_or_empty_frames",
            "pixel_aspect_ratio_square",
            "codec_and_pixel_format_valid",
            "video_decodes_without_errors",
            "audio_track_matches_video_length",
            "every_scene_has_a_visual_source",
            "code_visuals_documented_and_disclosed",
        ):
            self.assertEqual(checks.get(name), "pass", name)
        self.assertEqual(checks["contact_sheet_review_available"], "pass")
        self.assertEqual(report["qc_version"], "tahap4")
        self.assertEqual(report["container"]["video_codec"], "h264")
        self.assertEqual(report["container"]["audio_codec"], "aac")
        self.assertEqual(report["decode_errors"], [])

    def test_black_video_fails_frame_review(self):
        black = encode(self.root / "black.mp4", black=True, with_audio=False)
        plan = self.plan()
        for scene in plan["scenes"]:
            scene["media_file"] = str(black)
        with self.assertRaises(RuntimeError) as context:
            self.run_qc(plan, video=black)
        message = str(context.exception)
        self.assertIn("no_black_or_empty_frames", message)

    def test_undocumented_code_visual_is_rejected(self):
        plan = self.plan()
        plan["scenes"][1] = {"code_visual": {"visual_type": "timeline"}}
        with self.assertRaises(RuntimeError) as context:
            self.run_qc(plan)
        self.assertIn("code_visuals_documented_and_disclosed", str(context.exception))

    def test_documented_code_visual_passes(self):
        plan = self.plan()
        plan["scenes"][1] = {
            "visual_type": "code_visual",
            "code_visual": {"visual_type": "mechanism"},
            "code_visual_documentation": dict(DOCUMENTATION),
        }
        report = self.run_qc(plan)
        checks = {item["check"]: item["status"] for item in report["checks"]}
        self.assertEqual(checks["code_visuals_documented_and_disclosed"], "pass")

    def test_footage_replaced_by_a_code_visual_is_rejected(self):
        plan = self.plan()
        plan["scenes"][2].update({
            "code_visual": {"visual_type": "mechanism"},
            "code_visual_documentation": dict(DOCUMENTATION),
        })
        with self.assertRaises(RuntimeError) as context:
            self.run_qc(plan)
        self.assertIn("footage replaced by a code visual", str(context.exception))

    def test_scene_without_any_visual_source_is_rejected(self):
        plan = self.plan()
        plan["scenes"][3] = {"narration": "nothing to show"}
        with self.assertRaises(RuntimeError) as context:
            self.run_qc(plan)
        self.assertIn("every_scene_has_a_visual_source", str(context.exception))

    def test_render_must_match_the_central_timeline(self):
        plan = self.plan()
        spans = [(index * 0.8, (index + 1) * 0.8, 0.8) for index in range(5)]
        timeline = timeline_module.build_timeline(plan, spans, total_duration=99.0)
        with self.assertRaises(RuntimeError) as context:
            self.run_qc(plan, timeline=timeline)
        self.assertIn("render_matches_timeline_duration", str(context.exception))

    def test_matching_timeline_passes(self):
        plan = self.plan()
        spans = [(index * 0.8, (index + 1) * 0.8, 0.8) for index in range(5)]
        timeline = timeline_module.build_timeline(plan, spans, total_duration=4.0)
        report = self.run_qc(plan, timeline=timeline)
        self.assertIsNotNone(report["timeline"])
        self.assertEqual(report["timeline"]["problems"], [])

    def test_qc_report_is_written_as_json(self):
        report = self.run_qc(self.plan())
        path = qc.write_qc_report(report, self.root / "qc_report.json")
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "pass")
        self.assertIn("frame_review", payload)


class SampleAnalysisTests(unittest.TestCase):
    def test_repeated_frames_are_detected_without_ffmpeg(self):
        signature = bytes([120] * 64)
        samples = [
            {"time": index * 1.5, "mean": 120.0, "signature": signature}
            for index in range(5)
        ]
        review = qc.analyze_frame_samples(samples)
        self.assertEqual(review["duplicate_ratio"], 1.0)
        self.assertEqual(review["dark_frames"], [])

    def test_very_dark_frames_are_reported(self):
        samples = [{"time": 0.0, "mean": 1.2, "signature": bytes(64)}]
        self.assertEqual(qc.analyze_frame_samples(samples)["dark_frames"], [0.0])

    def test_the_closing_fade_is_not_a_broken_frame(self):
        # fps=1/1.5 assigns a frame to the nearest slot, so the final sample
        # (labelled 93.0 in a 93.77s film) actually shows the fade-out. That is
        # the render's intended bookend, not an empty frame.
        bright = bytes([80] * 64)
        samples = [
            {"time": 90.0, "mean": 80.0, "signature": bright},
            {"time": 91.5, "mean": 80.0, "signature": bright},
            {"time": 93.0, "mean": 0.0, "signature": bytes(64)},
        ]
        review = qc.analyze_frame_samples(samples, duration=93.77)
        self.assertEqual(review["dark_frames"], [])
        self.assertEqual(review["bookend_frames"], [93.0])

    def test_a_black_frame_in_the_middle_still_fails(self):
        bright = bytes([80] * 64)
        samples = [
            {"time": 30.0, "mean": 80.0, "signature": bright},
            {"time": 31.5, "mean": 0.0, "signature": bytes(64)},
            {"time": 33.0, "mean": 80.0, "signature": bright},
        ]
        review = qc.analyze_frame_samples(samples, duration=93.77)
        self.assertEqual(review["dark_frames"], [31.5])

    def test_fades_are_drawn_from_the_same_constants_the_gate_uses(self):
        self.assertGreater(qc.FADE_IN_SECONDS, 0)
        self.assertGreater(qc.FADE_OUT_SECONDS, 0)

    def test_generated_visual_key_frames_come_from_the_timeline(self):
        plan = {"scenes": [{"media_file": "a.mp4"}, {"media_file": "b.mp4"}]}
        timeline = timeline_module.build_timeline(
            plan, [(0.0, 4.0, 4.0), (4.0, 9.0, 5.0)], total_duration=9.0
        )
        stamps = qc._default_key_timestamps(timeline, 9.0)
        self.assertLessEqual(len(stamps), 12)
        self.assertTrue(all(0 <= value < 9.0 for value in stamps))


if __name__ == "__main__":
    unittest.main()
