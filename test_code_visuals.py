"""Tahap 4 tests: deterministic, documented code-generated visuals.

The three production shapes from the acceptance criteria are covered here:
a footage-dominant documentary, a documentary with a few illustrative
visualisations, and a production that needs supporting visuals because no
archive clip is available.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import code_visuals
import visual_fallback

HAS_PIL = code_visuals.PIL_AVAILABLE
HAS_FFMPEG = shutil.which("ffmpeg") is not None


def _scene(narration, media_file=None, **extra):
    scene = {"narration": narration, "visual_query": "supporting visual"}
    if media_file:
        scene["media_file"] = media_file
    scene.update(extra)
    return scene


DATED = (
    "In 1990 the colony held 20 percent of the valley. "
    "By 2010 it covered 45 percent of the forest. "
    "By 2020 it reached 70 percent of the whole basin."
)
PROCESS = (
    "First the water enters the pump and the valve opens. "
    "Then the engine pushes it through the pipe. "
    "Finally the sensor closes the valve again."
)


class PriorityTests(unittest.TestCase):
    def test_real_footage_is_never_replaced_by_a_diagram(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.mp4"
            clip.write_bytes(b"fake footage")
            decision = visual_fallback.plan_scene_visual(
                _scene(DATED, media_file=str(clip)),
                scene_index=1,
                duration=6.0,
            )
        self.assertEqual(decision["tier"], "real_footage")
        self.assertIsNone(decision["spec"])
        self.assertIn("never replaces", decision["reason"])

    def test_archive_documentation_outranks_a_data_visual(self):
        decision = visual_fallback.plan_scene_visual(
            _scene(DATED),
            scene_index=1,
            duration=6.0,
            real_footage_available=False,
            archive_available=True,
        )
        self.assertEqual(decision["tier"], "archive_documentation")
        self.assertIsNone(decision["spec"])

    def test_dated_narration_gets_a_data_visualisation(self):
        decision = visual_fallback.plan_scene_visual(
            _scene(DATED), scene_index=2, duration=6.0, real_footage_available=False
        )
        self.assertEqual(decision["rank"], 3)
        self.assertEqual(decision["tier"], "data_visualization")
        self.assertIn(decision["spec"]["visual_type"], ("timeline", "stat_chart"))

    def test_mechanism_narration_gets_an_explainer_animation(self):
        decision = visual_fallback.plan_scene_visual(
            _scene(PROCESS), scene_index=3, duration=6.0, real_footage_available=False
        )
        self.assertEqual(decision["rank"], 4)
        self.assertEqual(decision["tier"], "explainer_animation")
        self.assertIn(decision["spec"]["visual_type"], ("mechanism", "process"))

    def test_reconstruction_can_be_refused(self):
        decision = visual_fallback.plan_scene_visual(
            _scene("The herd moved across the open plain in a long line."),
            scene_index=4,
            duration=6.0,
            real_footage_available=False,
            allow_reconstruction=False,
        )
        if decision["rank"] == 5:
            self.assertIsNone(decision["spec"])
            self.assertEqual(decision["tier"], "unavailable")

    def test_every_generated_visual_is_labelled_illustrative(self):
        for narration in (DATED, PROCESS, "The herd moved across the open plain."):
            decision = visual_fallback.plan_scene_visual(
                _scene(narration), scene_index=1, duration=5.0, real_footage_available=False
            )
            spec = decision["spec"]
            self.assertTrue(spec["illustrative"])
            self.assertTrue(spec["disclosure"])
            self.assertGreaterEqual(spec["priority_rank"], 3)


class SpecTests(unittest.TestCase):
    def test_values_come_from_the_narration_only(self):
        spec = visual_fallback.build_visual_spec(
            _scene(DATED), duration=6.0, visual_type="stat_chart", scene_index=1
        )
        values = sorted(item["value"] for item in spec["data"]["series"])
        self.assertEqual(values, [20.0, 45.0, 70.0])
        self.assertIn("Narration, scene 1", spec["data_source"]["citation"])

    def test_documentation_records_every_required_field(self):
        spec = visual_fallback.build_visual_spec(
            _scene(DATED), duration=6.0, visual_type="timeline", scene_index=3
        )
        record = code_visuals.describe_visual(spec, scene_index=3, narration=DATED, start=12.0)
        self.assertEqual(code_visuals.documentation_errors(record), [])
        self.assertEqual(record["visual_type"], "timeline")
        self.assertEqual(record["timing"]["start"], 12.0)
        self.assertEqual(record["timing"]["duration"], 6.0)
        self.assertIn("component_version", record)
        self.assertTrue(record["synthetic"])
        self.assertFalse(record["is_archive_footage"])
        self.assertTrue(record["disclosure"])

    def test_unknown_visual_type_is_rejected(self):
        with self.assertRaises(ValueError):
            code_visuals.normalize_spec({"visual_type": "hologram", "duration": 3})

    def test_visual_plan_json_is_written(self):
        plan = {
            "scenes": [
                _scene(DATED, media_file="/tmp/does-not-exist.mp4"),
                _scene(PROCESS),
            ]
        }
        plans = visual_fallback.plan_fallbacks(plan, [5.0, 5.0], enabled=True)
        with tempfile.TemporaryDirectory() as tmp:
            path = visual_fallback.write_visual_plan(plans, str(Path(tmp) / "visual_plan.json"))
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["priority_order"][0]["tier"], "real_footage")
        self.assertEqual(payload["summary"]["scenes"], 2)


class ProductionShapeTests(unittest.TestCase):
    def test_footage_dominant_documentary_needs_no_code_visuals(self):
        with tempfile.TemporaryDirectory() as tmp:
            clips = []
            for index in range(4):
                clip = Path(tmp) / f"clip_{index}.mp4"
                clip.write_bytes(b"footage")
                clips.append(str(clip))
            plan = {"scenes": [_scene(DATED, media_file=clip) for clip in clips]}
            plans = visual_fallback.plan_fallbacks(plan, [5.0] * 4, enabled=True)
        summary = visual_fallback.visual_plan_summary(plans)
        self.assertEqual(summary["code_visuals"], 0)
        self.assertEqual(summary["footage_scenes"], 4)

    def test_mixed_documentary_keeps_footage_and_adds_some_visuals(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.mp4"
            clip.write_bytes(b"footage")
            plan = {
                "scenes": [
                    _scene(DATED, media_file=str(clip)),
                    _scene(PROCESS),
                    _scene("The herd moved across the open plain in a long line."),
                ]
            }
            plans = visual_fallback.apply_fallbacks(plan, [5.0, 5.0, 5.0], enabled=True)
        summary = visual_fallback.visual_plan_summary(plans)
        self.assertEqual(summary["footage_scenes"], 1)
        self.assertEqual(summary["code_visuals"], 2)
        self.assertEqual(plan["scenes"][0].get("code_visual"), None)
        self.assertEqual(plan["scenes"][1]["visual_type"], "code_visual")
        self.assertIn("code_visual_documentation", plan["scenes"][1])

    def test_disabled_visuals_leave_a_scene_without_a_source(self):
        plan = {"scenes": [_scene(DATED)]}
        plans = visual_fallback.plan_fallbacks(plan, [5.0], enabled=False)
        self.assertEqual(plans[0]["tier"], "disabled")
        self.assertIsNone(plans[0]["spec"])


@unittest.skipUnless(HAS_PIL, "Pillow is required to rasterise code visuals")
class DeterminismTests(unittest.TestCase):
    def test_identical_input_gives_identical_frames(self):
        spec = visual_fallback.build_visual_spec(_scene(DATED), duration=6.0, scene_index=1)
        self.assertEqual(
            code_visuals.frame_digest(spec, 45),
            code_visuals.frame_digest(spec, 45),
        )

    def test_a_frame_can_be_rendered_on_its_own(self):
        spec = visual_fallback.build_visual_spec(_scene(DATED), duration=6.0, scene_index=1)
        alone = code_visuals.frame_digest(spec, 120)
        for index in range(0, 121):
            code_visuals.render_frame_rgb(spec, index)
        self.assertEqual(alone, code_visuals.frame_digest(spec, 120))

    def test_animation_moves_forward_and_differs_by_spec(self):
        spec = visual_fallback.build_visual_spec(_scene(DATED), duration=6.0, scene_index=1)
        first = code_visuals.frame_digest(spec, 0)
        middle = code_visuals.frame_digest(spec, 90)
        self.assertNotEqual(first, middle)
        other = visual_fallback.build_visual_spec(
            _scene(DATED), duration=6.0, visual_type="timeline", scene_index=1
        )
        self.assertNotEqual(
            code_visuals.frame_digest(spec, 90), code_visuals.frame_digest(other, 90)
        )

    def test_seed_changes_random_components_only(self):
        orbit = visual_fallback.build_visual_spec(
            _scene("The particles orbit the core."), duration=4.0,
            visual_type="simulation", scene_index=1,
        )
        same = dict(orbit)
        same["seed"] = orbit["seed"] + 1
        self.assertNotEqual(
            code_visuals.frame_digest(orbit, 30),
            code_visuals.frame_digest(code_visuals.normalize_spec(same), 30),
        )

    def test_every_component_renders(self):
        for visual_type in code_visuals.VISUAL_TYPES:
            spec = visual_fallback.build_visual_spec(
                _scene(DATED), duration=3.0, visual_type=visual_type, scene_index=1
            )
            image = code_visuals.render_frame(spec, 30)
            self.assertEqual(image.size, (code_visuals.DEFAULT_WIDTH, code_visuals.DEFAULT_HEIGHT))
            self.assertGreater(len(image.convert("RGB").tobytes()), 0)

    def test_every_component_renders_its_first_frame(self):
        # Progress is 0 on the first frame. A band that grows out of nothing
        # produced an inverted rectangle there, and a real render aborted with
        # "y1 must be greater than or equal to y0".
        for visual_type in code_visuals.VISUAL_TYPES:
            spec = visual_fallback.build_visual_spec(
                _scene(DATED), duration=3.0, visual_type=visual_type, scene_index=1
            )
            image = code_visuals.render_frame(spec, 0)
            self.assertEqual(
                image.size, (code_visuals.DEFAULT_WIDTH, code_visuals.DEFAULT_HEIGHT)
            )

    def test_still_and_contact_sheet(self):
        specs = [
            visual_fallback.build_visual_spec(
                _scene(DATED), duration=3.0, visual_type=visual_type, scene_index=1
            )
            for visual_type in ("timeline", "stat_chart")
        ]
        with tempfile.TemporaryDirectory() as tmp:
            still = code_visuals.render_still(specs[0], 1.5, Path(tmp) / "still.png")
            sheet = code_visuals.contact_sheet(specs, Path(tmp) / "sheet.jpg")
            self.assertTrue(still.is_file())
            self.assertTrue(sheet.is_file())


@unittest.skipUnless(HAS_PIL and HAS_FFMPEG, "Pillow and FFmpeg are required")
class EncodingTests(unittest.TestCase):
    def test_code_visual_encodes_to_a_footage_compatible_clip(self):
        spec = visual_fallback.build_visual_spec(
            _scene(DATED), duration=1.5, scene_index=1
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "visual.mp4"
            code_visuals.render_visual_video(spec, output, preset="ultrafast", crf="28")
            self.assertTrue(output.is_file())
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(output)],
                capture_output=True, text=True,
            )
            payload = json.loads(probe.stdout or "{}")
        video = next(s for s in payload["streams"] if s["codec_type"] == "video")
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual((video["width"], video["height"]), (1080, 1920))
        self.assertEqual(video["pix_fmt"], "yuv420p")


if __name__ == "__main__":
    unittest.main()
