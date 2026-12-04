"""MM20 Fase B tests: per-sentence produce phase.

The blueprint's produce contract is pinned here with synthetic inputs (no
network, no provider calls): sentence grouping from the Fase A package,
Whisper alignment, the FB/YT safe-zone geometry for subtitles/fact pops/
sources, the fallback ladder's still probe and neighbour merge, the hook
swap, the MM20 QC gates, and QC's operator-CTA mode. Anything that would
need a live provider or a full render is covered by the monolith's own
test-suite; these tests guard the new MM20 behaviour only.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import main
import produce
import script
import qc

CTA = script.COMMENT_CTA
SCRIPT = (
    "What if the tower had never been finished? "
    "Workers raised the iron frame floor by floor. "
    "Rivets locked every joint in place. "
    "Parisians watched the skyline change forever. "
    + CTA
)
SENTENCES = script.split_script_sentences(SCRIPT)


def package_for(sentences, shares=()):
    return {
        "title": "The Iron Tower",
        "mood": "wondrous",
        "sentences": [
            {
                "number": index,
                "text": sentence,
                "source_name": f"Source {index}",
                "source_url": f"https://example.org/{index}",
                "visual": f"visual need {index}",
                "share_with_previous": index in shares,
            }
            for index, sentence in enumerate(sentences, 1)
        ],
        "fact_check": {"status": "pass"},
    }


class GroupingTests(unittest.TestCase):
    def test_shared_sentences_form_one_group(self):
        package = package_for(SENTENCES, shares={3})
        plan = produce.build_plan(SCRIPT, package=package)
        self.assertEqual(len(plan["scenes"]), len(SENTENCES) - 1)
        merged = plan["scenes"][1]
        self.assertEqual(merged["mm20_sentence_numbers"], [2, 3])
        self.assertIn(SENTENCES[1], merged["narration"])
        self.assertIn(SENTENCES[2], merged["narration"])
        starts = [scene["sentence_start"] for scene in plan["scenes"]]
        expected = []
        cursor = 0
        for scene in plan["scenes"]:
            expected.append(cursor)
            cursor += len(scene["mm20_sentence_numbers"])
        self.assertEqual(starts, expected)
        self.assertEqual(cursor, len(SENTENCES))

    def test_plan_carries_hook_cta_and_visual_plan(self):
        plan = produce.build_plan(SCRIPT, package=package_for(SENTENCES))
        self.assertEqual(plan["hook"], SENTENCES[0])
        self.assertEqual(plan["cta"]["text"], CTA)
        # MM31: the group's queries are the query-craft ladder; the exact
        # filmable intent still leads it (further rungs follow behind).
        self.assertEqual(plan["scenes"][0]["visual_queries"][0], "visual need 1")
        self.assertEqual(plan["mm20"]["sentence_count"], len(SENTENCES))
        self.assertEqual(len(plan["mm20"]["sources"]), len(SENTENCES))

    def test_sources_plate_excludes_no_claim_markers(self):
        package = package_for(SENTENCES)
        package["sentences"][1]["source_name"] = "No factual claim (CTA)."
        package["sentences"][1]["source_url"] = ""
        package["sentences"][3]["source_name"] = "No factual claim (opinion)."
        package["sentences"][3]["source_url"] = ""
        plan = produce.build_plan(SCRIPT, package=package)
        sources = plan["mm20"]["sources"]
        self.assertEqual(len(sources), len(SENTENCES) - 2)
        self.assertTrue(all(source["url"] for source in sources))
        self.assertFalse(any("No factual claim" in source["name"]
                             for source in sources))

    def test_script_without_exact_cta_is_rejected(self):
        with self.assertRaises(RuntimeError):
            produce.build_plan("What if it rained upward? Nobody knows.")



class AlignmentTests(unittest.TestCase):
    def test_word_timestamps_align_sentences(self):
        words = []
        cursor = 0.0
        for sentence in SENTENCES:
            for token in sentence.replace("?", " ").replace(".", " ").split():
                words.append({"word": token, "start": cursor, "end": cursor + 0.3})
                cursor += 0.35
        total = cursor
        events, word_events = produce.align_transcript(
            SENTENCES, {"words": words}, total
        )
        self.assertEqual([event["text"] for event in events], SENTENCES)
        previous_end = 0.0
        for event, marks in zip(events, word_events):
            self.assertGreaterEqual(event["start"], previous_end)
            self.assertGreater(event["end"], event["start"])
            self.assertTrue(marks)
            for mark in marks:
                self.assertGreaterEqual(mark["offset"], event["start"] - 0.01)
                self.assertLessEqual(
                    mark["offset"] + mark["duration"], event["end"] + 0.6
                )
            previous_end = event["end"]

    def test_segment_fallback_still_times_every_sentence(self):
        transcript = {"segments": [
            {"start": 0.0, "end": 4.0, "text": " ".join(SENTENCES[:2])},
            {"start": 4.0, "end": 9.0, "text": " ".join(SENTENCES[2:])},
        ]}
        events, word_events = produce.align_transcript(SENTENCES, transcript, 9.0)
        self.assertEqual(len(events), len(SENTENCES))
        self.assertTrue(all(marks for marks in word_events))

    def test_empty_transcript_falls_back_to_proportional_split(self):
        events, _ = produce.align_transcript(SENTENCES, {}, 20.0)
        self.assertEqual(len(events), len(SENTENCES))
        self.assertAlmostEqual(events[-1]["end"], 20.0, delta=1.0)


class SafeZoneTests(unittest.TestCase):
    def test_all_overlay_boxes_inside_safe_zone(self):
        self.assertEqual(produce.safe_zone_problems(), [])
        for name, (x0, y0, x1, y1) in produce.overlay_style_boxes().items():
            self.assertLessEqual(y1, produce.BOTTOM_UI_LIMIT_Y, name)
            self.assertLessEqual(x1, produce.RIGHT_RAIL_LIMIT_X, name)

    def test_legacy_bottom_captions_would_violate_the_zone(self):
        # The monolith's MarginV=320 puts the caption block bottom at
        # y=1600 — deep inside the forbidden bottom band. MM20 must not
        # regress to it.
        legacy_bottom = produce.CANVAS_H - 320
        self.assertGreater(legacy_bottom, produce.BOTTOM_UI_LIMIT_Y)
        problems = produce.safe_zone_problems(
            {"captions": (70, 1300, 1010, legacy_bottom)}
        )
        self.assertTrue(any("captions" in p for p in problems))

    def test_caption_events_fit_two_lines_in_the_safe_style(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(main, "OUT", Path(tmp)):
                word_events = []
                cursor = 0.0
                for sentence in SENTENCES:
                    marks = []
                    for token in sentence.split():
                        marks.append({"text": token, "offset": cursor,
                                      "duration": 0.3})
                        cursor += 0.35
                    word_events.append(marks)
                count = produce.build_mm20_captions(word_events)
                text = (Path(tmp) / "captions.ass").read_text(encoding="utf-8")
        self.assertGreater(count, 0)
        self.assertIn(f",{produce.CAPTION_MARGIN_V},1", text)
        for line in text.splitlines():
            if line.startswith("Dialogue:") and ",Default," in line:
                body = line.split(",,", 1)[-1]
                self.assertLessEqual(body.count(r"\N") + 1, 2, line)


class OverlayTests(unittest.TestCase):
    def _events(self):
        return [
            {"start": index * 5.0, "end": index * 5.0 + 4.0, "text": sentence}
            for index, sentence in enumerate(SENTENCES)
        ]

    def test_sources_plate_lists_plan_sources(self):
        plan = {"mm20": {"sources": [
            {"name": "World History Archive", "url": "https://example.org"},
            {"name": "Britannica", "url": ""},
        ]}}
        event = produce.sources_overlay_event(plan, 90.0)
        self.assertIn(",Sources,", event)
        self.assertIn("SOURCES", event)
        self.assertIn("World History Archive", event)
        self.assertIn(main.ass_time(90.0), event)
        self.assertIsNone(produce.sources_overlay_event({"mm20": {}}, 90.0))


def covered_scene(numbers, media="clip.mp4", confidence=0.9):
    return {
        "narration": "n",
        "media_file": media,
        "visual_type": "footage",
        "visual_verification": {"status": "approved", "confidence": confidence},
        "mm20_sentence_numbers": numbers,
        "sentence_start": numbers[0] - 1,
    }


class LadderTests(unittest.TestCase):
    def test_still_probe_marker_never_survives(self):
        plan = {"scenes": [
            {"narration": "a", "visual_query": "q1", "mm20_sentence_numbers": [1]},
            {"narration": "b", "visual_query": "q2", "mm20_sentence_numbers": [2]},
        ]}

        def fake_attach(plan_arg, limit_per_scene=4):
            scene = plan_arg["scenes"][0]
            scene.pop("code_visual", None)
            scene["reference_image"] = {"path": "still.jpg"}
            scene["media_file"] = "still.jpg"
            scene["visual_type"] = "reference_image"
            return {"attached": 1, "checked": 2}

        with mock.patch.object(main, "attach_reference_images", fake_attach):
            result = produce.attach_stills_for_uncovered(plan)
        self.assertEqual(result["attached"], 1)
        self.assertEqual(result["probed_scenes"], [1, 2])
        for scene in plan["scenes"]:
            self.assertNotIn("code_visual", scene)

    def test_uncovered_group_merges_into_previous_neighbour(self):
        plan = {"scenes": [
            covered_scene([1]),
            {"narration": "guest", "mm20_sentence_numbers": [2],
             "sentence_start": 1},
            covered_scene([3], media="other.mp4"),
        ]}
        merges = produce.merge_uncovered_groups(plan)
        self.assertEqual(len(plan["scenes"]), 2)
        self.assertEqual(plan["scenes"][0]["mm20_sentence_numbers"], [1, 2])
        self.assertEqual(plan["scenes"][1]["sentence_start"], 2)
        self.assertEqual(merges[0]["sentences"], [2])

    def test_first_group_uncovered_merges_forward(self):
        plan = {"scenes": [
            {"narration": "guest", "mm20_sentence_numbers": [1],
             "sentence_start": 0},
            covered_scene([2]),
        ]}
        produce.merge_uncovered_groups(plan)
        self.assertEqual(len(plan["scenes"]), 1)
        self.assertEqual(plan["scenes"][0]["mm20_sentence_numbers"], [1, 2])

    def test_nothing_covered_fails_closed(self):
        plan = {"scenes": [{"narration": "x", "mm20_sentence_numbers": [1]}]}
        with self.assertRaises(RuntimeError):
            produce.merge_uncovered_groups(plan)

    def test_hook_swap_moves_best_clip_to_the_front(self):
        plan = {"scenes": [
            covered_scene([1], media="weak.mp4", confidence=0.71),
            covered_scene([2], media="best.mp4", confidence=0.96),
            covered_scene([3], media="mid.mp4", confidence=0.8),
        ], "mm20": {}}
        record = produce.apply_hook_swap(plan)
        self.assertEqual(plan["scenes"][0]["media_file"], "best.mp4")
        self.assertEqual(plan["scenes"][1]["media_file"], "weak.mp4")
        self.assertEqual(record["hook_sentences"], [1])
        self.assertEqual(record["donor_sentences"], [2])

    def test_no_swap_when_first_clip_is_already_best(self):
        plan = {"scenes": [
            covered_scene([1], confidence=0.97),
            covered_scene([2], confidence=0.8),
        ], "mm20": {}}
        self.assertIsNone(produce.apply_hook_swap(plan))


class GateTests(unittest.TestCase):
    def _captions(self, tmp, sources=True, fact_pops=0):
        lines = ["Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello world"]
        if sources:
            lines.append(
                "Dialogue: 1,0:01:27.00,0:01:30.00,Sources,,0,0,0,,SOURCES"
            )
        lines += [
            f"Dialogue: 1,0:00:0{i}.00,0:00:0{i}.50,FactPop,,0,0,0,,POP {i}"
            for i in range(fact_pops)
        ]
        path = Path(tmp) / "captions.ass"
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def test_gates_pass_at_target_share(self):
        scenes = [covered_scene([i]) for i in range(1, 8)]
        scenes += [{
            "narration": "s", "media_file": "still.jpg",
            "visual_type": "reference_image",
            "visual_verification": {"status": "approved", "confidence": 0.9},
            "mm20_sentence_numbers": [i],
        } for i in range(8, 11)]
        plan = {"scenes": scenes, "mm20": {"sentence_count": 10}, "chapters": []}
        with tempfile.TemporaryDirectory() as tmp:
            gates = produce.mm20_quality_gates(plan, self._captions(tmp))
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_moving_footage_share"], "pass")
        self.assertEqual(checks["mm20_no_code_visuals"], "pass")
        self.assertEqual(checks["mm20_subtitle_safe_zone"], "pass")
        self.assertEqual(checks["mm20_sources_frame_present"], "pass")
        self.assertEqual(gates["summary"]["moving_footage_ratio"], 0.7)

    def test_below_target_share_warns_not_fails(self):
        scenes = [covered_scene([i]) for i in range(1, 4)]
        plan = {"scenes": scenes, "mm20": {"sentence_count": 10}, "chapters": []}
        with tempfile.TemporaryDirectory() as tmp:
            gates = produce.mm20_quality_gates(plan, self._captions(tmp))
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_moving_footage_share"], "warn")

    def test_code_visual_fails_the_gate(self):
        scene = covered_scene([1])
        scene["code_visual"] = {"title": "diagram"}
        plan = {"scenes": [scene], "mm20": {"sentence_count": 1}, "chapters": []}
        with tempfile.TemporaryDirectory() as tmp:
            gates = produce.mm20_quality_gates(plan, self._captions(tmp))
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_no_code_visuals"], "fail")

    def test_missing_fact_pop_events_warn(self):
        # MM32: the chapter-overlay gate is gone with the chapters; the
        # fact-pop gate takes its place.
        plan = {"scenes": [covered_scene([1])],
                "mm20": {"sentence_count": 1},
                "fact_pops": [{"sentence": 1, "number": "260",
                                "label": "species", "text": "260 species",
                                "at": 3.0}]}
        with tempfile.TemporaryDirectory() as tmp:
            gates = produce.mm20_quality_gates(
                plan, self._captions(tmp, fact_pops=0)
            )
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_fact_pops_present"], "warn")
        self.assertNotIn("mm20_chapter_overlays_present", checks)
        with tempfile.TemporaryDirectory() as tmp:
            gates = produce.mm20_quality_gates(
                plan, self._captions(tmp, fact_pops=2)
            )
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_fact_pops_present"], "pass")
        self.assertEqual(
            gates["summary"]["fact_pops"],
            {"count": 1, "texts": ["260 species"]},
        )

    def test_adjacent_move_repeat_fails_the_gate(self):
        plan = {"scenes": [covered_scene([1])],
                "mm20": {"sentence_count": 1},
                "edit_shots": [
                    {"motion": "push_in"}, {"motion": "push_in"},
                    {"motion": "static"},
                ]}
        with tempfile.TemporaryDirectory() as tmp:
            gates = produce.mm20_quality_gates(plan, self._captions(tmp))
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_adjacent_move_repeat"], "fail")
        self.assertEqual(gates["summary"]["adjacent_move_repeats"], 1)
        plan["edit_shots"] = [
            {"motion": "push_in"}, {"motion": "static"},
            {"motion": "pull_out"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            gates = produce.mm20_quality_gates(plan, self._captions(tmp))
        checks = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(checks["mm20_adjacent_move_repeat"], "pass")
        self.assertEqual(gates["summary"]["move_variety"], 3)


class MusicTests(unittest.TestCase):
    def test_bundled_tracks_exist_with_licences(self):
        for mood in ("tense", "mysterious", "chill", "classic", "wondrous"):
            path, provenance = produce.music_for_mood(mood)
            self.assertIsNotNone(path, mood)
            self.assertTrue(path.is_file(), mood)
            self.assertTrue(provenance, mood)
        self.assertEqual(produce.music_for_mood("bogus"), (None, None))
        licences = (produce.MUSIC_DIR / "LICENSES.md").read_text(encoding="utf-8")
        self.assertIn("CC BY", licences)


HAS_FFMPEG = shutil.which("ffmpeg") is not None


@unittest.skipUnless(HAS_FFMPEG, "FFmpeg is required for the QC review")
class QcOperatorCtaTests(unittest.TestCase):
    def test_closing_cta_text_mode_accepts_the_comment_cta(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = root / "documentary.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=size=1080x1920:rate=30:duration=4",
                "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=44100:duration=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", "-g", "30", str(clip),
            ], check=True, capture_output=True)
            captions = root / "captions.ass"
            captions.write_text(
                "[Events]\n"
                "Dialogue: 0,0:00:00.20,0:00:01.80,Default,,0,0,0,,Hello.\n",
                encoding="utf-8",
            )
            scene = {"media_file": str(clip),
                     "license_info": {"status": "confirmed"},
                     "visual_verification": {"status": "approved"}}
            plan = {"script": SCRIPT, "scenes": [dict(scene) for _ in range(5)]}
            with mock.patch.object(qc, "MIN_DURATION", 3.0):
                report = qc.run_qc(
                    str(clip), plan, 4.0, captions_path=str(captions),
                    output_dir=str(root), sample_interval=1.0,
                    closing_cta_text=CTA,
                )
                # The monolith's playlist rule must still reject the
                # comment CTA (run_qc is fail-closed and raises): MM20
                # opts out explicitly instead of weakening the shared gate.
                with self.assertRaises(RuntimeError):
                    qc.run_qc(
                        str(clip), plan, 4.0, captions_path=str(captions),
                        output_dir=str(root), sample_interval=1.0,
                    )
        checks = {c["check"]: c["status"] for c in report["checks"]}
        self.assertEqual(checks["script_ends_with_cta"], "pass")


if __name__ == "__main__":
    unittest.main()
