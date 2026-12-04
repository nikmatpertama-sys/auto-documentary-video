"""Audio post tests: loudness target, music audibility, the SFX layer.

The user's verdict on the pre-MM31 films: "SFX tidak ada, musik tidak
terasa ada". These tests pin the fixes: the final mix normalises to
-14 LUFS with the measured value recorded by QC, the music bed's level
is measured in voice-free windows and its gain default is raised, and
the SFX stem is a real typed event layer (hook riser + impact, scene
whooshes only, chapter sub hits, closing sting) whose events are
counted from what was actually mixed.
"""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import main
import mm20_produce as produce
import qc
import reference_style

HAS_FFMPEG = shutil.which("ffmpeg") is not None


class LoudnormTargetTests(unittest.TestCase):
    def test_final_mix_normalises_to_minus_14_lufs(self):
        source = Path(main.__file__).read_text(encoding="utf-8")
        targets = re.findall(r"loudnorm=I=(-\d+)", source)
        self.assertTrue(targets)
        self.assertTrue(all(target == "-14" for target in targets), targets)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg required")
class LoudnessMetricTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.video = self.root / "fixture.mp4"
        # 6s: tone for 2s, silence for 2s, tone for 2s - the middle gap
        # is the voice-free window the bed metric must find.
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "color=c=0x404040:s=270x480:r=30:d=6",
                "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000:d=2",
                "-f", "lavfi", "-i",
                "anullsrc=r=48000:cl=stereo:d=2",
                "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000:d=2",
                "-filter_complex",
                "[1:a][2:a][3:a]concat=n=3:v=0:a=1[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(self.video),
            ],
            check=True,
        )

    def test_lufs_metric_is_measured(self):
        loudness = qc.probe_loudness_lufs(self.video)
        self.assertIsNotNone(loudness["integrated_lufs"])
        self.assertIsNotNone(loudness["true_peak_dbtp"])

    def test_music_bed_metric_reads_voice_free_windows(self):
        timeline = {
            "tracks": {
                "voiceover": {
                    "items": [
                        {"start": 0.0, "end": 2.0},
                        {"start": 4.0, "end": 6.0},
                    ]
                }
            }
        }
        windows = qc.vo_free_windows(timeline, 6.0)
        self.assertEqual(windows, [(2.0, 4.0)])
        bed = qc.probe_music_bed_level(self.video, timeline, 6.0)
        self.assertEqual(bed["music_bed_windows"], 1)
        # The gap is digital silence in this fixture: the metric must
        # report a very low level, proving it measures the window and
        # not the whole mix (whose tone segments are loud).
        self.assertIsNotNone(bed["music_bed_level_db"])
        self.assertLess(bed["music_bed_level_db"], -50)

    def test_music_gain_default_is_audible(self):
        # -23 dB under ducking was the "music is not felt" failure.
        self.assertGreaterEqual(main.MUSIC_GAIN_DB, -19.0)


class MusicFallbackTests(unittest.TestCase):
    def test_empty_music_dir_falls_back_to_synthesis(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with mock.patch.object(produce, "MUSIC_DIR", Path(temp_dir)):
                track, provenance = produce.music_for_mood("mysterious")
        self.assertIsNone(track)
        self.assertIsNone(provenance)

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg required")
    def test_synthesis_fallback_still_produces_a_bed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "bed.wav"
            with mock.patch.dict("os.environ", {}, clear=False):
                import os

                os.environ.pop("MM20_MUSIC_FILE", None)
                result = reference_style.build_music_bed(
                    3.0, output, ffmpeg_binary="ffmpeg"
                )
            self.assertTrue(Path(result).is_file())
            self.assertGreater(Path(result).stat().st_size, 10000)


class SfxEventGrammarTests(unittest.TestCase):
    def test_event_list_for_an_example_plan(self):
        events = main.sfx_event_list(
            60.0,
            [0.0, 20.0, 41.0],
            chapter_starts=[20.0, 41.0],
            closing_start=57.0,
        )
        kinds = [event["kind"] for event in events]
        self.assertEqual(kinds[0], "riser")
        self.assertIn("impact", kinds)
        # Whooshes only on the two scene transitions.
        self.assertEqual(kinds.count("whoosh"), 2)
        self.assertEqual(kinds.count("chapter_hit"), 2)
        self.assertEqual(kinds.count("sting"), 1)
        by_kind = {}
        for event in events:
            by_kind.setdefault(event["kind"], []).append(event["at"])
        self.assertEqual(by_kind["impact"], [0.55])
        self.assertEqual(by_kind["riser"], [0.05])
        self.assertEqual(by_kind["whoosh"], [20.0, 41.0])
        self.assertEqual(by_kind["sting"], [57.0])
        # Punctuation sits below the transition sounds.
        chapter = next(e for e in events if e["kind"] == "chapter_hit")
        self.assertLess(chapter["gain_db"], 0)

    def test_out_of_range_cues_are_dropped(self):
        events = main.sfx_event_list(
            30.0, [0.0, 10.0], chapter_starts=[45.0], closing_start=None
        )
        self.assertFalse(any(e["kind"] == "chapter_hit" for e in events))
        self.assertFalse(any(e["kind"] == "sting" for e in events))


class SfxStemTests(unittest.TestCase):
    def test_mix_graph_has_a_source_per_event_kind(self):
        commands = []

        def fake_run(command):
            commands.append(command)

        def fake_builder(path, run_command=None, **_kwargs):
            return Path(path)

        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(main, "OUT", Path(temp_dir)), \
                mock.patch.object(main, "SFX_ENABLED", True), \
                mock.patch.object(
                    reference_style, "music_bed_available", return_value=True
                ), \
                mock.patch.object(
                    reference_style, "build_whoosh", side_effect=fake_builder
                ), \
                mock.patch.object(
                    reference_style, "build_impact", side_effect=fake_builder
                ), \
                mock.patch.object(
                    reference_style, "build_riser", side_effect=fake_builder
                ), \
                mock.patch.object(
                    reference_style, "build_sub_hit", side_effect=fake_builder
                ), \
                mock.patch.object(
                    reference_style, "build_sting", side_effect=fake_builder
                ), \
                mock.patch.object(main, "run", side_effect=fake_run):
            result = main.build_sfx_track(
                60.0, [0.0, 20.0, 41.0],
                chapter_starts=[20.0, 41.0], closing_start=57.0,
            )
            events_file = Path(temp_dir) / "sfx_events.json"
            recorded = json.loads(events_file.read_text(encoding="utf-8"))
        self.assertIsNotNone(result)
        graph = next(
            part for command in commands for part in command if "adelay" in part
        )
        # 7 events: riser, impact, 2 whooshes, 2 chapter hits, sting.
        self.assertIn("amix=inputs=7", graph)
        self.assertEqual(len(recorded), 7)
        self.assertEqual(
            {event["kind"] for event in recorded},
            {"riser", "impact", "whoosh", "chapter_hit", "sting"},
        )
        self.assertEqual(main.PIPELINE_STATE["sfx_events"], recorded)


class SfxGateTests(unittest.TestCase):
    def _statuses(self, plan):
        gates = produce.mm20_quality_gates(plan, "unused.ass")
        return {c["check"]: c["status"] for c in gates["checks"]}

    def test_empty_recorded_events_fail_the_gate(self):
        statuses = self._statuses({"scenes": [], "sfx_events": []})
        self.assertEqual(statuses["mm20_sfx_events_present"], "fail")

    def test_recorded_events_pass_the_gate(self):
        plan = {"scenes": [], "sfx_events": [{"kind": "impact", "at": 0.55}]}
        statuses = self._statuses(plan)
        self.assertEqual(statuses["mm20_sfx_events_present"], "pass")

    def test_plans_without_the_key_are_not_judged(self):
        statuses = self._statuses({"scenes": []})
        self.assertNotIn("mm20_sfx_events_present", statuses)


if __name__ == "__main__":
    unittest.main()
