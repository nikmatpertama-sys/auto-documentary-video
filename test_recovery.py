"""Tahap 4 tests: scene failure isolation, fallback recovery and stability."""

import json
import tempfile
import unittest
from pathlib import Path

import code_visuals
import main
import timeline as timeline_module
import visual_fallback

DATED = (
    "In 1990 the colony held 20 percent of the valley. "
    "By 2010 it covered 45 percent of the forest. "
    "By 2020 it reached 70 percent of the whole basin."
)
PROCESS = (
    "First the water enters the pump and the valve opens. "
    "Then the engine pushes it through the pipe."
)
RECONSTRUCTION = "The herd moved across the open plain in a long line."


class DiscoveryFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def clip(self, name):
        path = Path(self.tmp.name) / name
        path.write_bytes(b"synthetic footage")
        return str(path)

    def test_only_failed_scenes_receive_a_generated_visual(self):
        clips = [self.clip(f"clip_{index}.mp4") for index in range(2)]
        plan = {
            "scenes": [
                {"narration": DATED, "media_file": clips[0]},
                {"narration": PROCESS, "visual_status": "unavailable"},
                {"narration": DATED, "media_file": clips[1]},
                {"narration": RECONSTRUCTION, "visual_status": "unavailable"},
            ]
        }
        visual_fallback.apply_fallbacks(plan, [5.0] * 4, enabled=True)
        self.assertIsNone(plan["scenes"][0].get("code_visual"))
        self.assertIsNone(plan["scenes"][2].get("code_visual"))
        self.assertEqual(plan["scenes"][0]["media_file"], clips[0])
        self.assertEqual(plan["scenes"][2]["media_file"], clips[1])
        self.assertEqual(plan["scenes"][1]["visual_type"], "code_visual")
        self.assertEqual(plan["scenes"][3]["visual_type"], "code_visual")
        for index in (1, 3):
            record = plan["scenes"][index]["code_visual_documentation"]
            self.assertTrue(record["disclosure"])
            self.assertTrue(record["illustrative"])
        self.assertTrue(main.ensure_every_scene_has_a_visual_source(plan))

    def test_a_scene_with_no_permitted_visual_stops_before_rendering(self):
        plan = {
            "scenes": [
                {"narration": RECONSTRUCTION, "visual_status": "unavailable"},
            ]
        }
        visual_fallback.apply_fallbacks(
            plan, [5.0], enabled=True, allow_reconstruction=False
        )
        self.assertIsNone(plan["scenes"][0].get("code_visual"))
        with self.assertRaises(RuntimeError) as context:
            main.ensure_every_scene_has_a_visual_source(plan)
        self.assertIn("Scenes [1]", str(context.exception))

    def test_disabled_visuals_keep_the_old_fail_closed_behaviour(self):
        plan = {"scenes": [{"narration": PROCESS, "visual_status": "unavailable"}]}
        visual_fallback.apply_fallbacks(plan, [5.0], enabled=False)
        with self.assertRaises(RuntimeError):
            main.ensure_every_scene_has_a_visual_source(plan)


class RecoveryTests(unittest.TestCase):
    def test_replanning_is_idempotent(self):
        plan = {
            "scenes": [
                {"narration": PROCESS, "visual_status": "unavailable"},
                {"narration": RECONSTRUCTION, "visual_status": "unavailable"},
            ]
        }
        first = visual_fallback.plan_fallbacks(plan, [5.0, 5.0], enabled=True)
        visual_fallback.apply_fallbacks(plan, [5.0, 5.0], enabled=True)
        snapshots = [
            code_visuals.spec_hash(scene["code_visual"]) for scene in plan["scenes"]
        ]
        second = visual_fallback.plan_fallbacks(plan, [5.0, 5.0], enabled=True)
        self.assertEqual(first, second)
        self.assertEqual(
            snapshots,
            [code_visuals.spec_hash(scene["code_visual"]) for scene in plan["scenes"]],
        )

    def test_resuming_after_a_discovery_failure_keeps_the_same_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.mp4"
            clip.write_bytes(b"footage")
            plan = {
                "scenes": [
                    {"narration": DATED, "media_file": str(clip)},
                    {"narration": PROCESS, "visual_status": "unavailable"},
                ]
            }
            spans = [(0.0, 5.0, 5.0), (5.0, 10.0, 5.0)]
            visual_fallback.apply_fallbacks(plan, [span[2] for span in spans], enabled=True)
            first = timeline_module.build_timeline(plan, spans, total_duration=10.0)
            saved = timeline_module.save_timeline(
                first, Path(tmp) / "timeline.json"
            )
            # A resumed run rebuilds the timeline from the same plan and inputs.
            second = timeline_module.build_timeline(plan, spans, total_duration=10.0)
            loaded = timeline_module.load_timeline(saved)
        self.assertEqual(first, second)
        self.assertEqual(first, loaded)
        self.assertEqual(first["tracks"]["video"]["items"][1]["source_type"], "code_visual")

    def test_timeline_survives_a_retime_then_resync(self):
        plan = {
            "scenes": [
                {"media_file": "a.mp4"},
                {"code_visual": {"visual_type": "timeline"}},
            ]
        }
        timeline = timeline_module.build_timeline(
            plan, [(0.0, 4.0, 4.0), (4.0, 9.0, 5.0)], total_duration=9.0
        )
        timeline_module.retime_scene(timeline, 1, 6.0)
        timeline_module.resync(timeline)
        self.assertEqual(timeline["duration"], 11.0)
        self.assertEqual(timeline_module.validate_timeline(timeline), [])
        self.assertEqual(
            timeline_module.timeline_summary(timeline)["code_visual_scenes"], 1
        )


class ProviderPolicyTests(unittest.TestCase):
    def test_no_environment_switch_can_skip_the_visual_or_licence_gate(self):
        import inspect

        source = inspect.getsource(main.fetch_footage)
        for bypass in ("SKIP_VISUAL", "SKIP_LICENSE", "DISABLE_VISUAL", "BYPASS"):
            self.assertNotIn(bypass, source)
        self.assertIn("FOOTAGE_LICENSE_REQUIRED", source)

    def test_credential_values_are_never_written_to_the_scene_plan(self):
        plan = {
            "scenes": [
                {
                    "narration": PROCESS,
                    "media_file": "clip.mp4",
                    "license_info": {"status": "confirmed", "licence": "CC0"},
                    "visual_verification": {"status": "approved", "confidence": 0.9},
                }
            ]
        }
        visual_fallback.apply_fallbacks(plan, [5.0], enabled=True)
        payload = json.dumps(plan).lower()
        for marker in ("api_key=", "bearer ", "authorization", "secret"):
            self.assertNotIn(marker, payload)

    def test_generated_visuals_are_never_marked_as_archive_footage(self):
        plan = {"scenes": [{"narration": PROCESS, "visual_status": "unavailable"}]}
        plans = visual_fallback.apply_fallbacks(plan, [5.0], enabled=True)
        documentation = plan["scenes"][0]["code_visual_documentation"]
        self.assertTrue(documentation["synthetic"])
        self.assertFalse(documentation["is_archive_footage"])
        self.assertTrue(documentation["disclosure"])
        self.assertIsNone(documentation["output_path"])
        self.assertIsNotNone(plans[0]["spec"])


if __name__ == "__main__":
    unittest.main()
