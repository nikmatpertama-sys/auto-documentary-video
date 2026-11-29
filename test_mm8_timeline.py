"""Tahap 4 tests: one centralized timeline for every produced element."""

import json
import tempfile
import unittest
from pathlib import Path

import main
import timeline as timeline_module


ASS_FIXTURE = """[Script Info]
Title: Test
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,64,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,4,0,2,60,60,120,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.50,0:00:02.80,Default,,0,0,0,,In 1990 the colony held 20 percent.
Dialogue: 0,0:00:03.20,0:00:07.90,Default,,0,0,0,,The pump moves the water.
Dialogue: 0,0:00:12.10,0:00:15.40,Default,,0,0,0,,The herd crossed the plain.
"""


def _plan():
    return {
        "title": "Timeline fixture",
        "topic": "timeline",
        "scenes": [
            {
                "media_file": "output/clip_1.mp4",
                "narration": "In 1990 the colony held 20 percent.",
                "visual_type": "footage",
            },
            {
                "narration": "The pump moves the water.",
                "visual_type": "code_visual",
                "code_visual": {"visual_type": "mechanism", "duration": 6.0},
                "code_visual_documentation": {
                    "visual_type": "mechanism",
                    "illustrative": True,
                    "disclosure": "Illustrative visual - not archive footage",
                    "component_version": "1.0.0",
                    "output_path": "output/scene_2.mp4",
                },
            },
            {
                "media_file": "output/clip_3.mp4",
                "narration": "The herd crossed the plain.",
                "visual_type": "footage",
            },
        ],
    }


SPANS = [(0.0, 4.0, 4.0), (4.0, 10.0, 6.0), (10.0, 16.0, 6.0)]
SENTENCES = [
    {"start": 0.0, "end": 2.8, "text": "In 1990 the colony held 20 percent."},
    {"start": 3.2, "end": 7.9, "text": "The pump moves the water."},
    {"start": 12.1, "end": 15.4, "text": "The herd crossed the plain."},
]


class TimelineBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.captions = Path(self.tmp.name) / "captions.ass"
        self.captions.write_text(ASS_FIXTURE, encoding="utf-8")

    def build(self):
        return timeline_module.build_timeline(
            _plan(),
            SPANS,
            SENTENCES,
            16.0,
            fps=30,
            width=1080,
            height=1920,
            captions_path=self.captions,
            music={"path": "output/music_bed.wav", "gain_db": -24},
            sfx={"path": "output/sfx_track.wav", "events": [
                {"kind": "impact", "at": 0.55},
                {"kind": "whoosh", "at": 4.0},
                {"kind": "whoosh", "at": 10.0},
            ]},
            transition="cut",
        )

    def test_every_element_lands_on_one_timeline(self):
        timeline = self.build()
        tracks = timeline["tracks"]
        self.assertEqual(
            set(tracks),
            {"video", "voiceover", "subtitles", "music", "sound_effects", "transitions"},
        )
        sources = [item["source_type"] for item in tracks["video"]["items"]]
        self.assertEqual(sources, ["footage", "code_visual", "footage"])
        self.assertEqual(len(tracks["voiceover"]["items"]), 3)
        self.assertEqual(len(tracks["subtitles"]["items"]), 3)
        self.assertEqual(len(tracks["sound_effects"]["items"]), 3)
        self.assertEqual(len(tracks["transitions"]["items"]), 2)
        self.assertEqual(tracks["music"]["item"]["gain_db"], -24)
        self.assertEqual(timeline["duration"], 16.0)
        self.assertEqual(timeline_module.validate_timeline(timeline), [])

    def test_code_visual_keeps_its_documentation_identity(self):
        item = self.build()["tracks"]["video"]["items"][1]
        self.assertEqual(item["visual_type"], "code_visual")
        self.assertEqual(item["code_visual_type"], "mechanism")
        self.assertTrue(item["illustrative"])
        self.assertTrue(item["disclosure"])
        self.assertEqual(item["component_version"], "1.0.0")

    def test_subtitles_are_read_from_the_burned_captions(self):
        subtitles = [item for item in self.build()["tracks"]["subtitles"]["items"]]
        self.assertEqual(subtitles[0]["start"], 0.5)
        self.assertEqual(subtitles[0]["end"], 2.8)
        self.assertTrue(subtitles[0]["text"].startswith("In 1990"))

    def test_summary_counts_the_mix(self):
        summary = timeline_module.timeline_summary(self.build())
        self.assertEqual(summary["scenes"], 3)
        self.assertEqual(summary["footage_scenes"], 2)
        self.assertEqual(summary["code_visual_scenes"], 1)
        self.assertEqual(summary["subtitle_events"], 3)
        self.assertTrue(summary["has_music"])
        self.assertEqual(summary["problems"], [])

    def test_save_and_load_roundtrip(self):
        timeline = self.build()
        path = timeline_module.save_timeline(timeline, Path(self.tmp.name) / "timeline.json")
        loaded = timeline_module.load_timeline(path)
        self.assertEqual(loaded["duration"], timeline["duration"])
        self.assertEqual(len(loaded["tracks"]["video"]["items"]), 3)
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(payload["fps"], 30)

    def test_alias_entry_points_build_the_same_timeline(self):
        expected = self.build()
        scenes = [{"media_file": "output/clip_1.mp4"}, {"code_visual": {"visual_type": "timeline"}},
                  {"media_file": "output/clip_3.mp4"}]
        self.assertEqual(
            timeline_module.build_production_timeline({"scenes": scenes}, SPANS, total_duration=16.0)["duration"],
            timeline_module.create_timeline({"scenes": scenes}, SPANS, total_duration=16.0)["duration"],
        )
        self.assertEqual(expected["duration"], 16.0)


class RetimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        captions = Path(self.tmp.name) / "captions.ass"
        captions.write_text(ASS_FIXTURE, encoding="utf-8")
        self.timeline = timeline_module.build_timeline(
            _plan(), SPANS, SENTENCES, 16.0, captions_path=captions,
            music={"path": "output/music_bed.wav", "gain_db": -24},
            sfx={"path": "output/sfx_track.wav", "events": [{"kind": "whoosh", "at": 10.0}]},
        )

    def test_longer_scene_moves_everything_after_it(self):
        timeline_module.retime_scene(self.timeline, 2, 9.0)
        items = timeline_module.scene_items(self.timeline)
        self.assertEqual(items[1]["duration"], 9.0)
        self.assertEqual(items[1]["end"], 13.0)
        self.assertEqual(items[2]["start"], 13.0)
        self.assertEqual(items[2]["end"], 19.0)
        self.assertEqual(self.timeline["duration"], 19.0)
        self.assertEqual(timeline_module.validate_timeline(self.timeline), [])

    def test_voice_and_subtitles_after_the_boundary_follow(self):
        timeline_module.retime_scene(self.timeline, 2, 9.0)
        voice = timeline_module.track_items(self.timeline, "voiceover")
        subtitles = timeline_module.track_items(self.timeline, "subtitles")
        self.assertEqual(voice[2]["start"], 15.1)
        self.assertEqual(subtitles[2]["start"], 15.1)
        # Sentences before the boundary stay put.
        self.assertEqual(voice[0]["start"], 0.0)

    def test_music_bed_covers_the_new_length(self):
        timeline_module.retime_scene(self.timeline, 2, 3.0)
        music = self.timeline["tracks"]["music"]["item"]
        self.assertEqual(music["end"], self.timeline["duration"])

    def test_sound_effect_moves_with_its_scene(self):
        timeline_module.retime_scene(self.timeline, 2, 9.0)
        effects = timeline_module.track_items(self.timeline, "sound_effects")
        self.assertEqual(effects[0]["at"], 13.0)

    def test_shortening_scene_three_back_to_the_original_duration(self):
        timeline_module.retime_scene(self.timeline, 2, 9.0)
        timeline_module.retime_scene(self.timeline, 2, 6.0)
        self.assertEqual(self.timeline["duration"], 16.0)
        self.assertEqual(timeline_module.validate_timeline(self.timeline), [])

    def test_unknown_scene_is_rejected(self):
        with self.assertRaises(KeyError):
            timeline_module.retime_scene(self.timeline, 9, 4.0)


class ValidationTests(unittest.TestCase):
    def test_gap_between_scenes_is_reported(self):
        timeline = timeline_module.build_timeline(
            {"scenes": [{"media_file": "a.mp4"}, {"media_file": "b.mp4"}]},
            [(0.0, 4.0, 4.0), (5.0, 9.0, 4.0)],
            total_duration=9.0,
        )
        problems = timeline_module.validate_timeline(timeline)
        self.assertTrue(any("starts at" in problem for problem in problems))

    def test_scene_without_any_source_is_reported(self):
        timeline = timeline_module.build_timeline(
            {"scenes": [{"narration": "nothing to show"}]},
            [(0.0, 4.0, 4.0)],
            total_duration=4.0,
        )
        problems = timeline_module.validate_timeline(timeline)
        self.assertTrue(any("neither footage nor a code visual" in p for p in problems))

    def test_mismatched_total_duration_is_reported(self):
        timeline = timeline_module.build_timeline(
            {"scenes": [{"media_file": "a.mp4"}]},
            [(0.0, 4.0, 4.0)],
            total_duration=11.0,
        )
        problems = timeline_module.validate_timeline(timeline)
        self.assertTrue(any("timeline is" in problem for problem in problems))


class MainIntegrationTests(unittest.TestCase):
    def test_main_exposes_the_tahap_four_switches(self):
        self.assertIsInstance(main.ENABLE_CODE_VISUALS, bool)
        self.assertIsInstance(main.ALLOW_RECONSTRUCTION_VISUALS, bool)
        self.assertGreaterEqual(main.QC_SAMPLE_INTERVAL_SECONDS, 0.5)
        self.assertLessEqual(main.QC_SAMPLE_INTERVAL_SECONDS, 3.0)

    def test_render_refuses_an_undocumented_code_visual(self):
        scene = {
            "code_visual": {"visual_type": "timeline", "duration": 2.0},
            "code_visual_documentation": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError) as context:
                main.render_code_visual_scene(scene, 2.0, Path(tmp) / "scene.mp4")
        self.assertIn("undocumented", str(context.exception))

    def test_render_refuses_an_illustrative_visual_without_disclosure(self):
        scene = {
            "code_visual": {"visual_type": "timeline", "duration": 2.0},
            "code_visual_documentation": {
                "visual_type": "timeline",
                "purpose": "explain",
                "data_source": {},
                "rendering_params": {},
                "generator": {},
                "timing": {},
                "component_version": "1.0.0",
                "illustrative": True,
                "disclosure": "",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError) as context:
                main.render_code_visual_scene(scene, 2.0, Path(tmp) / "scene.mp4")
        self.assertIn("disclosure", str(context.exception))


if __name__ == "__main__":
    unittest.main()
