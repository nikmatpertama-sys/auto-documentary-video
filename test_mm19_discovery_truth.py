"""MM19 tests: footage discovery/selection truth, from run #171's diagnosis.

Run #171 (Eiffel, 2026-12-03) passed QC but stayed degraded for reasons that
were NOT quota: Pixabay hit its fixed 48-request ceiling before the last
scene, fake entities ("How", "Eiffel Tower Rose") and generic "{name} close
up" queries poisoned discovery, the failure reason hid all 9 vision
rejections behind a 600-char truncation, a vision-accepted reference still
was recorded as unverified/unconfirmed by QC, one still was held 28.9s as a
single shot, and a modern Eiffel shot was rejected for not being an 1889
illustration when it would have beaten the static code timeline.

Each test pins one of those fixes.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import editor
import footage_queries
import main
import qc

HAS_FFMPEG = shutil.which("ffmpeg") is not None

EIFFEL_AI_ENTITIES = [
    {"name": "How", "type": "entity"},
    {"name": "Eiffel Tower Rose", "type": "entity"},
    {"name": "Eiffel Tower", "type": "object"},
]

EIFFEL_NARRATION = (
    "What if a single iron lattice could change the world? "
    "Designed by the engineering firm of Alexandre Gustave Eiffel, "
    "the tower rose from 1887 to 1889 using 7,300 tons of wrought iron."
)


class PixabayBudgetTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(main.FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN)

    def tearDown(self):
        main.FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN.clear()
        main.FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN.update(self._saved)

    def test_pixabay_scales_with_scene_count(self):
        # Run #171: 48 requests were exhausted before scene 6, so Pixabay
        # 203402 and 21800 were never downloaded. A 6-scene run must give
        # Pixabay more than its old fixed ceiling.
        budgets = main.configure_footage_budget(6)
        self.assertGreater(budgets["Pixabay"], 48)
        self.assertEqual(budgets["Pixabay"], 88)

    def test_pixabay_has_a_ceiling_above_the_old_fixed_value(self):
        self.assertIn("Pixabay", main.FOOTAGE_SOURCE_REQUEST_CEILING)
        self.assertGreater(main.FOOTAGE_SOURCE_REQUEST_CEILING["Pixabay"], 48)


class EntityHygieneTests(unittest.TestCase):
    def test_sentence_openers_never_become_entities(self):
        entities = footage_queries.detect_entities(EIFFEL_NARRATION)
        names = [entry["name"] for entry in entities]
        self.assertNotIn("How", names)
        self.assertNotIn("What", names)

    def test_narration_verb_phrase_is_not_an_entity(self):
        self.assertTrue(footage_queries.is_spurious_entity_name("How"))
        self.assertTrue(footage_queries.is_spurious_entity_name("Eiffel Tower Rose"))
        self.assertFalse(footage_queries.is_spurious_entity_name("Eiffel Tower"))
        self.assertFalse(footage_queries.is_spurious_entity_name("Gustave Eiffel"))
        self.assertFalse(footage_queries.is_spurious_entity_name("Exposition Universelle"))

    def test_ai_block_spurious_entities_are_dropped(self):
        cleaned = footage_queries.normalize_visual_research(
            {"entities": EIFFEL_AI_ENTITIES}
        )
        names = [entry["name"] for entry in cleaned["entities"]]
        self.assertEqual(names, ["Eiffel Tower"])

    def test_research_plan_has_no_junk_queries(self):
        plan = footage_queries.build_visual_research_plan(
            {
                "narration": EIFFEL_NARRATION,
                "visual_query": "Eiffel Tower silhouette at sunset",
                "visual_research": {
                    "subject": "Eiffel Tower silhouette",
                    "entities": EIFFEL_AI_ENTITIES,
                },
            },
            topic="Pembangunan Menara Eiffel tahun 1889",
        )
        names = [entry["name"] for entry in plan["entities"]]
        self.assertNotIn("How", names)
        self.assertNotIn("Eiffel Tower Rose", names)
        queries = [item["query"] for item in footage_queries.queries_from_visual_plan(plan)]
        self.assertFalse(any("How close up" in query for query in queries))
        self.assertFalse(any("Eiffel Tower Rose" in query for query in queries))

    def test_generic_entity_gets_no_close_up_query(self):
        needs = footage_queries._entity_need(
            {"name": "Eiffel Tower", "canonical": "eiffel tower", "type": "entity"},
            {"search_terms": ["1889"]},
        )
        queries = [query for need in needs for query in need["queries"]]
        self.assertFalse(any("close up" in query for query in queries))
        self.assertIn("Eiffel Tower footage", queries)


class FailureReasonTests(unittest.TestCase):
    def test_vision_rejections_are_named_not_hidden(self):
        # Run #171 scene 2: 9 vision checks, all rejected — plan.json showed
        # only the NASA download skips.
        reason = main.build_visual_failure_reason(
            checked=9,
            ranked_total=19,
            vision_rejections=[
                {
                    "reason": (
                        "modern footage of the Eiffel Tower at sunset, not an "
                        "1889 illustration of crowds entering its entrance"
                    )
                }
            ]
            * 9,
            license_rejections=[],
            download_errors=[
                "NASA GSFC_20121127: Downloaded source is neither native 9:16"
            ],
            generic_attempted=True,
        )
        self.assertIn("9 candidate(s) rejected by visual verification", reason)
        self.assertIn("modern footage of the Eiffel Tower at sunset", reason)
        self.assertIn("generic-footage tier was also tried", reason)

    def test_failure_reason_is_not_truncated(self):
        # The old code cut the whole string at 600 chars. Each distinct
        # reason is still capped at 220 chars for readability, but the
        # string as a whole keeps every rejection instead of being cut.
        reason = main.build_visual_failure_reason(
            checked=2,
            ranked_total=2,
            vision_rejections=[
                {"reason": "first distinct reason: " + "x" * 400},
                {"reason": "second distinct reason: " + "y" * 400},
            ],
            license_rejections=[],
            download_errors=[],
        )
        self.assertIn("first distinct reason: " + "x" * 190, reason)
        self.assertIn("second distinct reason: " + "y" * 190, reason)
        self.assertGreater(len(reason), 600)

    def test_no_candidates_reason_unchanged(self):
        reason = main.build_visual_failure_reason(
            checked=0,
            ranked_total=0,
            vision_rejections=[],
            license_rejections=[],
            download_errors=[],
        )
        self.assertEqual(reason, "No candidate passed the metadata relevance filter.")


class ReferenceStillTruthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _scene6(self):
        return {
            "narration": "Critics called it an eyesore.",
            "visual_query": "Eiffel Tower tourists",
            "visual_research": {"subject": "tourists on observation deck"},
            "visual_verification": {
                "status": "approved",
                "provider": "OpenRouter key 2",
                "confidence": 0.93,
                "reason": "Tourists looking at Paris from the Eiffel Tower",
            },
            "license_info": {
                "status": "confirmed",
                "name": "CC BY 2.0",
                "evidence": "CC BY 2.0",
                "reuse_allowed": True,
            },
            "media_file": str(self.root / "still.jpg"),
        }

    def test_verification_report_gains_the_still_scene(self):
        # Run #171: footage_verification.json had no scene-6 entry at all.
        report = {
            "schema": "mm7-footage-verification",
            "scene_count": 6,
            "approved_scenes": 4,
            "unverified_scenes": [2, 6],
            "scenes": [
                {
                    "scene": index,
                    "verification": {"status": "approved" if index != 6 else "unverified"},
                }
                for index in (1, 3, 4, 5)
            ],
        }
        (self.root / "footage_verification.json").write_text(
            json.dumps(report), encoding="utf-8"
        )
        plan = {"scenes": [{}, {}, {}, {}, {}, self._scene6()]}
        record = {
            "scene": 6,
            "source": "Wikimedia Commons",
            "title": "Tourists looking at Paris from the Eiffel Tower (34861306904).jpg",
            "page_url": "https://commons.wikimedia.org/wiki/File:34861306904.jpg",
            "image_url": "https://upload.wikimedia.org/example.jpg",
        }
        old_cwd = os.getcwd()
        os.chdir(self.root)
        try:
            main._record_reference_image_verifications(plan, [record])
        finally:
            os.chdir(old_cwd)
        payload = json.loads(
            (self.root / "footage_verification.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload["approved_scenes"], 5)
        self.assertNotIn(6, payload["unverified_scenes"])
        still = next(item for item in payload["scenes"] if item["scene"] == 6)
        self.assertEqual(still["verification"]["status"], "approved")
        self.assertEqual(still["verification"]["confidence"], 0.93)
        self.assertEqual(still["accepted"]["license"]["status"], "confirmed")

    def test_attach_records_verification_and_licence_on_the_scene(self):
        entry = {
            "source": "Wikimedia Commons",
            "title": "Tourists looking at Paris from the Eiffel Tower (34861306904).jpg",
            "description": "Tourists on the Eiffel Tower",
            "image_url": "https://upload.wikimedia.org/example.jpg",
            "image_fallback_url": "",
            "page_url": "https://commons.wikimedia.org/wiki/File:34861306904.jpg",
            "author": "Mark Bonica",
            "license": "CC BY 2.0",
            "license_url": "https://creativecommons.org/licenses/by/2.0/",
        }
        still = self.root / "reference" / "scene_06.jpg"
        scene = {
            "narration": "Critics called it an eyesore.",
            "visual_query": "Eiffel Tower tourists",
            "code_visual": {"visual_type": "timeline"},
        }
        plan = {"scenes": [scene]}
        old_cwd = os.getcwd()
        os.chdir(self.root)
        try:
            with (
                mock.patch.object(main, "REFERENCE_IMAGES_ENABLED", True),
                mock.patch.object(main, "OUT", self.root),
                mock.patch.object(
                    main.reference_media,
                    "find_reference_images",
                    return_value=[entry],
                ),
                mock.patch.object(
                    main.reference_media,
                    "download_image",
                    side_effect=lambda _entry, dest: Path(dest).parent.mkdir(
                        parents=True, exist_ok=True
                    )
                    or Path(dest).write_bytes(b"fake-image"),
                ),
                mock.patch.object(
                    main,
                    "verify_footage_visually",
                    return_value=(
                        True,
                        0.93,
                        "Tourists looking at Paris from the Eiffel Tower",
                        "OpenRouter key 2",
                    ),
                ),
            ):
                result = main.attach_reference_images(plan)
        finally:
            os.chdir(old_cwd)
        self.assertEqual(result["attached"], 1)
        self.assertEqual(scene["visual_type"], "reference_image")
        self.assertEqual(scene["visual_verification"]["status"], "approved")
        self.assertEqual(scene["visual_verification"]["confidence"], 0.93)
        self.assertEqual(scene["visual_verification"]["provider"], "OpenRouter key 2")
        self.assertEqual(scene["license_info"]["status"], "confirmed")
        self.assertTrue(scene["license_reuse_confirmed"])
        # And the rewritten plan.json carries the records QC reads.
        saved = json.loads((self.root / "plan.json").read_text(encoding="utf-8"))
        saved_scene = saved["scenes"][0]
        self.assertEqual(saved_scene["visual_verification"]["status"], "approved")
        self.assertEqual(saved_scene["license_info"]["status"], "confirmed")

    @unittest.skipUnless(HAS_FFMPEG, "FFmpeg is required for the final QC review")
    def test_qc_counts_accepted_still_as_verified(self):
        captions = self.root / "captions.ass"
        captions.write_text(
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.20,0:00:01.80,Default,,0,0,0,,In 1990 the colony held 20 percent.\n"
            "Dialogue: 0,0:00:02.00,0:00:03.80,Default,,0,0,0,,Then the pump moved the water.\n",
            encoding="utf-8",
        )
        clip = self.root / "documentary.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=size=1080x1920:rate=30:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", "-g", "30", str(clip),
            ],
            check=True,
            capture_output=True,
        )
        scene = self._scene6()
        scene["media_file"] = str(clip)
        plan = {
            "script": (
                "In 1990 the colony held 20 percent. Check out our playlist "
                "The Bigger Picture in 1 Minute for the next story."
            ),
            "scenes": [dict(scene) for _ in range(5)],
        }
        with mock.patch.object(qc, "MIN_DURATION", 3.0):
            report = qc.run_qc(
                str(clip),
                plan,
                4.0,
                str(captions),
                output_dir=str(self.root),
                sample_interval=1.0,
            )
        checks = {item["check"]: item["status"] for item in report["checks"]}
        self.assertEqual(checks["footage_visually_verified"], "pass")
        self.assertEqual(checks["footage_licences_confirmed"], "pass")
        self.assertEqual(report["quality"]["unverified_scenes"], [])
        self.assertEqual(report["quality"]["unconfirmed_licence_scenes"], [])
        self.assertEqual(report["quality"]["vision_confidence"]["verified_scenes"], 5)


class LongStillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.still = Path(self.tmp.name) / "still.jpg"
        self.still.write_bytes(b"fake-image")

    def _plan_shots(self, duration, bounds=None):
        scene = {"visual_type": "reference_image", "media_file": str(self.still)}
        plan = {"scenes": [scene]}
        spans = [(0.0, duration, duration)]
        return editor.plan_shots(
            plan,
            spans,
            probe=lambda _path: {
                "duration": 0.0, "width": 1080, "height": 1920, "window": None,
            },
            sentence_bounds={1: bounds or []},
        )

    def test_long_still_is_cut_into_several_shots(self):
        # Run #171 scene 6: 28.9s, one shot, one push_in.
        result = self._plan_shots(28.9, bounds=[5.0, 10.0, 15.0, 20.0, 25.0])
        shots = result["shots"]
        self.assertGreater(len(shots), 1)
        self.assertLessEqual(len(shots), editor.MAX_SHOTS)
        motions = [shot["motion"] for shot in shots]
        self.assertGreater(len(set(motions)), 1)
        total = sum(shot["duration"] for shot in shots)
        # Shots cover the scene plus its outgoing cross-fade (MM17).
        self.assertAlmostEqual(total, 28.9 + editor.DEFAULT_TRANSITION_SECONDS, places=1)
        for shot in shots:
            self.assertGreaterEqual(shot["duration"], editor.MIN_SHOT_SECONDS)

    def test_short_still_stays_one_shot(self):
        # MM31 lowered the split threshold from the MM19 10s to 6s (no
        # still may hold longer than that without a visual change), so
        # the "short" fixture is now 5s; an 8s still splits - see
        # test_shot_variation.py.
        result = self._plan_shots(5.0)
        self.assertEqual(len(result["shots"]), 1)
        self.assertEqual(result["shots"][0]["motion"], "push_in")

    def test_still_shots_keep_their_assigned_motion(self):
        commands = []

        def capture(command):
            commands.append(" ".join(str(part) for part in command))

        still = Path(self.tmp.name) / "still2.jpg"
        still.write_bytes(b"fake-image")
        for motion in ("push_in", "pan_right"):
            editor.render_still_shot(
                {
                    "index": 1,
                    "duration": 3.0,
                    "source": str(still),
                    "motion": motion,
                    "punch_in": 1.0,
                },
                str(Path(self.tmp.name) / f"out-{motion}.mp4"),
                run_command=capture,
            )
        self.assertEqual(len(commands), 2)
        self.assertNotEqual(commands[0], commands[1])


class GenericTierTests(unittest.TestCase):
    def test_historic_scene_gets_subject_queries(self):
        queries = main.generic_footage_queries(
            {
                "visual_query": "Eiffel Tower opening ceremony 1889",
                "visual_research": {
                    "period": "1880s",
                    "entities": [
                        {"name": "Eiffel Tower", "type": "object"},
                        {"name": "Exposition Universelle", "type": "event"},
                    ],
                },
            }
        )
        self.assertEqual(queries, ["Eiffel Tower", "Exposition Universelle"])

    def test_non_historic_scene_gets_no_generic_tier(self):
        self.assertEqual(
            main.generic_footage_queries(
                {
                    "visual_query": "ants on a leaf",
                    "visual_research": {"period": "", "entities": []},
                }
            ),
            [],
        )

    def test_period_terms_stripped_when_no_entities(self):
        queries = main.generic_footage_queries(
            {
                "visual_query": "Eiffel Tower opening ceremony 1889",
                "visual_research": {"period": "1880s", "entities": []},
            }
        )
        self.assertEqual(queries, ["Eiffel Tower opening ceremony"])

    def test_period_mismatch_detection(self):
        self.assertTrue(
            main._is_period_mismatch_rejection(
                "modern footage of the Eiffel Tower at sunset, not an "
                "1889 illustration of crowds entering its entrance"
            )
        )
        self.assertFalse(
            main._is_period_mismatch_rejection(
                "a gravitational-waves animation with on-screen text"
            )
        )
        self.assertFalse(
            main._is_period_mismatch_rejection(
                "no Eiffel Tower visible in the frames"
            )
        )


if __name__ == "__main__":
    unittest.main()
