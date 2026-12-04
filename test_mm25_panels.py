"""MM25 regression tests: the 3-panel stack for landscape footage.

User grammar (2026-12-04): most source footage is landscape; instead of
force-cropping one clip into the vertical frame, a landscape scene shows
THREE different clips stacked in one scene, and a panel only moves while
the sentence it illustrates is being spoken — the other two panels hold
a frozen frame.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import editor
import mm20_produce as produce

HAS_FFMPEG = shutil.which("ffmpeg") is not None


def fake_info(width=1280, height=720, duration=30.0, segments=None):
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "window": (0.0, duration),
        "segments": segments if segments is not None else [(0.0, duration)],
    }


class GeometryTests(unittest.TestCase):
    def test_panels_tile_the_canvas_exactly(self):
        panels = editor.panel_geometry(1080, 1920, 3)
        self.assertEqual(len(panels), 3)
        self.assertEqual(panels[0], (0, 0, 1080, 640))
        self.assertEqual(panels[1], (0, 640, 1080, 640))
        self.assertEqual(panels[2], (0, 1280, 1080, 640))
        total = sum(w * h for _x, _y, w, h in panels)
        self.assertEqual(total, 1080 * 1920)


class PlanShotsPanelTests(unittest.TestCase):
    def _plan(self):
        return {"scenes": [{
            "narration": "One. Two.",
            "media_file": "a.mp4",
            "visual_type": "footage",
            "mm20_panels": {
                "clips": [
                    {"source": "a.mp4", "in_point": 1.0, "freeze_point": 2.0,
                     "speed": 1.0, "crop_bias": 0.5},
                    {"source": "b.mp4", "in_point": 0.0, "freeze_point": 1.0,
                     "speed": 1.0, "crop_bias": 0.5},
                    {"source": "c.mp4", "in_point": 3.0, "freeze_point": 4.0,
                     "speed": 1.0, "crop_bias": 0.5},
                ],
                "windows": [
                    {"start": 0.0, "end": 4.0, "panel": 0},
                    {"start": 4.0, "end": 8.0, "panel": 1},
                ],
            },
        }]}

    def test_panel_scene_becomes_one_panel_shot(self):
        plan = self._plan()
        result = editor.plan_shots(
            plan, [(0.0, 8.0, 8.0)], probe=lambda path: fake_info()
        )
        self.assertEqual(len(result["shots"]), 1)
        shot = result["shots"][0]
        self.assertEqual(shot["kind"], "panel_layout")
        sources = [panel["source"] for panel in shot["panels"]]
        self.assertEqual(sources, ["a.mp4", "b.mp4", "c.mp4"])
        self.assertEqual(len(set(sources)), 3)
        self.assertEqual(result["scene_rows"][0]["layout"], "panels")
        # The transition tail extends the last window to the visual length.
        self.assertEqual(
            shot["panel_windows"][-1]["end"], shot["duration"]
        )

    def test_invalid_panel_spec_falls_back_to_normal_shots(self):
        plan = self._plan()
        plan["scenes"][0]["mm20_panels"]["clips"] = plan["scenes"][0][
            "mm20_panels"
        ]["clips"][:2]
        result = editor.plan_shots(
            plan, [(0.0, 8.0, 8.0)], probe=lambda path: fake_info()
        )
        self.assertTrue(result["shots"])
        self.assertTrue(
            all(shot["kind"] == "footage" for shot in result["shots"])
        )


class FilterGraphTests(unittest.TestCase):
    def _shot(self):
        return {
            "index": 1,
            "duration": 8.0,
            "panels": [
                {"source": "a.mp4", "in_point": 1.0, "freeze_point": 2.0,
                 "speed": 1.0, "crop_bias": 0.5},
                {"source": "b.mp4", "in_point": 0.0, "freeze_point": 1.0,
                 "speed": 1.0, "crop_bias": 0.5},
                {"source": "c.mp4", "in_point": 3.0, "freeze_point": 4.0,
                 "speed": 0.8, "crop_bias": 0.5},
            ],
            "panel_windows": [
                {"start": 0.0, "end": 4.0, "panel": 0},
                {"start": 4.0, "end": 8.0, "panel": 1},
            ],
        }

    def test_graph_stacks_three_panels(self):
        graph = editor.panel_shot_filter(self._shot(), width=1080,
                                         height=1920, fps=30)
        self.assertIn("vstack=inputs=3", graph)
        self.assertEqual(graph.count("scale=1080:640"), 6)
        # Frozen windows hold a frame via tpad clone; panel 2 never plays
        # in this map, so both of its pieces are frozen.
        self.assertEqual(graph.count("tpad=stop_mode=clone"), 4)

    def test_active_panel_advances_its_playhead(self):
        shot = self._shot()
        shot["panel_windows"] = [
            {"start": 0.0, "end": 2.0, "panel": 0},
            {"start": 2.0, "end": 4.0, "panel": 1},
            {"start": 4.0, "end": 6.0, "panel": 0},
        ]
        graph = editor.panel_shot_filter(shot, width=1080, height=1920,
                                         fps=30)
        # Panel 0 plays twice: second play starts where the first ended
        # (in_point 1.0 + 2.0s of source).
        self.assertIn("trim=start=1.000", graph)
        self.assertIn("trim=start=3.000", graph)


def make_scene(index, sentences, media=None, **extra):
    scene = {
        "narration": "n",
        "media_file": media if media is not None else f"clip{index}.mp4",
        "visual_type": "footage",
        "mm20_sentence_numbers": list(sentences),
        "sentence_start": sentences[0] - 1,
    }
    scene.update(extra)
    return scene


class AssignPanelLayoutTests(unittest.TestCase):
    def _world(self, count=5, width=1280, height=720):
        scenes = [make_scene(i + 1, [i + 1]) for i in range(count)]
        events = [
            {"start": i * 4.0, "end": i * 4.0 + 3.5, "text": "s"}
            for i in range(count)
        ]
        spans = [(i * 4.0, i * 4.0 + 4.0, 4.0) for i in range(count)]
        infos = {
            scene["media_file"]: fake_info(width, height)
            for scene in scenes
        }
        return scenes, spans, events, infos

    def test_landscape_groups_get_distinct_triples(self):
        scenes, spans, events, infos = self._world()
        plan = {"scenes": scenes, "mm20": {"sentence_count": 5}}
        records = produce.assign_panel_layouts(
            plan, spans, events, probe=lambda path: infos[path]
        )
        self.assertTrue(records)
        for record in records:
            scene = scenes[record["scene"] - 1]
            sources = [
                clip["source"] for clip in scene["mm20_panels"]["clips"]
            ]
            self.assertEqual(len(set(sources)), 3)
            # Panel 0 is always the group's own clip.
            self.assertEqual(sources[0], scene["media_file"])
        # A clip donates to at most one other group.
        donations = []
        for record in records:
            donations.extend(
                d for d in record["donors"] if d != record["scene"]
            )
        self.assertEqual(len(donations), len(set(donations)))
        self.assertEqual(
            plan["mm20"]["panel_layouts"], records
        )

    def test_portrait_groups_never_host_panels(self):
        scenes, spans, events, infos = self._world(width=720, height=1280)
        plan = {"scenes": scenes, "mm20": {"sentence_count": 5}}
        records = produce.assign_panel_layouts(
            plan, spans, events, probe=lambda path: infos[path]
        )
        self.assertEqual(records, [])
        self.assertTrue(all("mm20_panels" not in s for s in scenes))

    def test_landscape_donors_are_preferred_over_portrait(self):
        scenes = [
            make_scene(1, [1]),
            make_scene(2, [2]),
            make_scene(3, [3]),
            make_scene(4, [4]),
        ]
        events = [
            {"start": i * 4.0, "end": i * 4.0 + 3.5, "text": "s"}
            for i in range(4)
        ]
        spans = [(i * 4.0, i * 4.0 + 4.0, 4.0) for i in range(4)]
        infos = {
            "clip1.mp4": fake_info(1280, 720),
            "clip2.mp4": fake_info(720, 1280),   # portrait neighbour
            "clip3.mp4": fake_info(1280, 720),
            "clip4.mp4": fake_info(1280, 720),
        }
        plan = {"scenes": scenes, "mm20": {"sentence_count": 4}}
        records = produce.assign_panel_layouts(
            plan, spans, events, probe=lambda path: infos[path]
        )
        first = next(r for r in records if r["scene"] == 1)
        self.assertEqual(first["donors"], [1, 3, 4])

    def test_windows_follow_sentences_round_robin(self):
        scene = make_scene(1, [1, 2, 3, 4])
        events = [
            {"start": i * 3.0, "end": i * 3.0 + 2.5, "text": "s"}
            for i in range(4)
        ]
        windows = produce._panel_windows(scene, (0.0, 12.0, 12.0), events)
        self.assertEqual(
            [w["panel"] for w in windows], [0, 1, 2, 0]
        )
        self.assertEqual(windows[0]["start"], 0.0)
        self.assertEqual(windows[-1]["end"], 12.0)

    def test_infeasible_donor_is_skipped(self):
        # Scene 1 carries three sentences, so every panel must PLAY for
        # ~4s. Its neighbours only have 0.5s of black-free material —
        # not coverable even at half speed — so scene 1 gets no layout.
        scenes = [
            make_scene(1, [1, 2, 3]),
            make_scene(2, [4]),
            make_scene(3, [5]),
            make_scene(4, [6]),
        ]
        events = [
            {"start": i * 4.0, "end": i * 4.0 + 3.5, "text": "s"}
            for i in range(6)
        ]
        spans = [(0.0, 12.0, 12.0), (12.0, 16.0, 4.0),
                 (16.0, 20.0, 4.0), (20.0, 24.0, 4.0)]
        infos = {"clip1.mp4": fake_info(1280, 720)}
        for name in ("clip2.mp4", "clip3.mp4", "clip4.mp4"):
            infos[name] = fake_info(1280, 720, duration=30.0,
                                    segments=[(0.0, 0.5)])
        plan = {"scenes": scenes, "mm20": {"sentence_count": 6}}
        records = produce.assign_panel_layouts(
            plan, spans, events, probe=lambda path: infos[path]
        )
        self.assertFalse(any(r["scene"] == 1 for r in records))
        self.assertNotIn("mm20_panels", scenes[0])


class PanelGateTests(unittest.TestCase):
    def _gates(self, scenes, total=1):
        plan = {"scenes": scenes, "mm20": {"sentence_count": total},
                "chapters": []}
        gates = produce.mm20_quality_gates(plan, "")
        return {c["check"]: c["status"] for c in gates["checks"]}, gates

    def _landscape_scene(self, panels=False):
        scene = {
            "narration": "n",
            "media_file": "a.mp4",
            "visual_type": "footage",
            "mm20_sentence_numbers": [1],
            "source_video_dimensions": {"width": 1280, "height": 720},
            "visual_verification": {"status": "approved"},
        }
        if panels:
            scene["mm20_panels"] = {"clips": [{}, {}, {}], "windows": []}
        return scene

    def test_landscape_without_panels_warns(self):
        checks, gates = self._gates([self._landscape_scene()])
        self.assertEqual(checks["mm20_panel_layout_coverage"], "warn")
        self.assertEqual(gates["summary"]["landscape_groups"], 1)
        self.assertEqual(gates["summary"]["panel_layout_groups"], 0)

    def test_landscape_with_panels_passes(self):
        checks, gates = self._gates([self._landscape_scene(panels=True)])
        self.assertEqual(checks["mm20_panel_layout_coverage"], "pass")
        self.assertEqual(gates["summary"]["panel_layout_groups"], 1)

    def test_portrait_film_passes_trivially(self):
        scene = self._landscape_scene()
        scene["source_video_dimensions"] = {"width": 720, "height": 1280}
        checks, _gates = self._gates([scene])
        self.assertEqual(checks["mm20_panel_layout_coverage"], "pass")


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg is required for the panel render")
class PanelRenderSmokeTests(unittest.TestCase):
    def _clip(self, root, name, source):
        path = root / name
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", source,
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt",
             "yuv420p", str(path)],
            check=True, capture_output=True,
        )
        return str(path)

    def _avg_colour(self, video, at, y):
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(at), "-i", video,
             "-frames:v", "1", "-vf",
             f"crop=1080:640:0:{y},scale=1:1", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "-"],
            check=True, capture_output=True,
        )
        raw = result.stdout
        return raw[0], raw[1], raw[2]

    def _region_diff(self, video, t1, t2, y):
        def frame(at):
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", str(at), "-i", video,
                 "-frames:v", "1", "-vf",
                 f"crop=1080:640:0:{y},scale=64:36", "-f", "rawvideo",
                 "-pix_fmt", "rgb24", "-"],
                check=True, capture_output=True,
            )
            return result.stdout

        a, b = frame(t1), frame(t2)
        self.assertEqual(len(a), len(b))
        return sum(abs(x - z) for x, z in zip(a, b)) / len(a)

    def test_rendered_stack_moves_only_the_active_panel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            moving = self._clip(
                root, "moving.mp4",
                "testsrc2=size=640x360:rate=30:duration=6",
            )
            green = self._clip(
                root, "green.mp4", "color=c=green:size=640x360:rate=30:duration=6"
            )
            blue = self._clip(
                root, "blue.mp4", "color=c=blue:size=640x360:rate=30:duration=6"
            )
            shot = {
                "index": 1,
                "duration": 3.0,
                "panels": [
                    {"source": moving, "in_point": 0.5, "freeze_point": 1.0,
                     "speed": 1.0, "crop_bias": 0.5},
                    {"source": green, "in_point": 0.0, "freeze_point": 1.0,
                     "speed": 1.0, "crop_bias": 0.5},
                    {"source": blue, "in_point": 0.0, "freeze_point": 1.0,
                     "speed": 1.0, "crop_bias": 0.5},
                ],
                "panel_windows": [
                    {"start": 0.0, "end": 1.5, "panel": 0},
                    {"start": 1.5, "end": 3.0, "panel": 1},
                ],
            }
            output = str(root / "stack.mp4")
            editor.render_panel_shot(
                shot, output, width=1080, height=1920, fps=30,
                preset="ultrafast",
            )
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "stream=width,height:format=duration", "-of", "csv",
                 output],
                check=True, capture_output=True, text=True,
            ).stdout
            self.assertIn("1080,1920", probe)
            # Middle panel is the green clip; bottom is the blue clip.
            _r, g, _b = self._avg_colour(output, 0.6, 640)
            self.assertGreater(g, 90)
            _r, _g, b = self._avg_colour(output, 0.6, 1280)
            self.assertGreater(b, 120)
            # The blue panel is frozen in both windows: identical region.
            self.assertLess(self._region_diff(output, 0.6, 2.4, 1280), 1.5)
            # The top panel plays a moving test pattern in window 1.
            self.assertGreater(self._region_diff(output, 0.3, 1.2, 0), 2.0)


if __name__ == "__main__":
    unittest.main()
