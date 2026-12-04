"""MM26 regression tests: relevance fixed upstream + MM25 visual defects.

Production evidence (check report on run 47252944832): the Fase A visual
intents are stage directions no catalogue can film ("Split-screen:
Nomura's jellyfish next to an adult human silhouette for scale",
"lower-third cites detikInet"), verification judged candidates against
those same abstractions, and no query ever used the species' Latin
names — so a bearded man's portrait passed as "human scale" and a hydra
microscopy still passed as jellyfish tentacles. These tests pin the
filmable normalisation and the Latin-name query path on the REAL
jellyfish draft package intents.
"""

import unittest

import editor
import footage_queries
import main
import mm20_produce as produce
import mm20_script
import qc as qc_module

# The real visual intents of the giant-jellyfish draft package
# (Fase A run 47148560932), verbatim.
REAL_INTENTS = {
    1: "Low-angle underwater shot of a bus-sized jellyfish silhouette "
       "drifting through dark blue water, with a faint bus-scale shadow "
       "for comparison.",
    2: "News-style underwater clip of a giant jellyfish pulsing in deep "
       "water; lower-third cites detikInet.",
    3: "Slow push-in on the jellyfish bell as tentacles trail out of frame.",
    4: "Measured graphic overlay beside lion’s mane jellyfish footage, "
       "with a 36-meter marker extending across the screen.",
    5: "Macro shot of tentacles; animated neurotoxin warning icon "
       "appears near the stinging cells.",
    6: "Split-screen: Nomura’s jellyfish next to an adult human "
       "silhouette for scale.",
    7: "Wide shot of jellyfish drifting in open blue water, light rays "
       "cutting through the surface.",
    8: "Return to the bus-sized jellyfish silhouette; match cut from a "
       "passing bus shape to the drifting jellyfish.",
    9: "Slow orbit around the giant jellyfish as the music swells.",
    10: "Calm ocean surface with a comment icon overlay and on-screen "
        "prompt for viewer suggestions.",
}

EXPECTED_SEARCH = {
    1: "bus-sized jellyfish drifting through dark blue water",
    2: "giant jellyfish pulsing in deep water",
    3: "jellyfish bell as tentacles trail",
    4: "lion’s mane jellyfish",
    5: "tentacles",
    6: "Nomura’s jellyfish",
    7: "jellyfish drifting in open blue water, "
       "light rays cutting through the surface",
    8: "bus-sized jellyfish",
    9: "giant jellyfish",
    10: "Calm ocean surface",
}

STAGE_WORDS = (
    "split-screen", "overlay", "lower-third", "graphic", "icon",
    "animated", "marker", "on-screen", "prompt", "cites", "silhouette",
    "for comparison", "for scale", "match cut", "news-style",
)


class SearchVisualTests(unittest.TestCase):
    def test_real_intents_normalise_to_filmable_phrases(self):
        for number, intent in REAL_INTENTS.items():
            with self.subTest(sentence=number):
                self.assertEqual(
                    mm20_script.normalize_search_visual(intent),
                    EXPECTED_SEARCH[number],
                )

    def test_no_stage_vocabulary_survives(self):
        for intent in REAL_INTENTS.values():
            cleaned = mm20_script.normalize_search_visual(intent).lower()
            for word in STAGE_WORDS:
                self.assertNotIn(word, cleaned, intent)

    def test_already_filmable_intent_is_untouched(self):
        intent = "Fishing boats hauling nets full of jellyfish"
        self.assertEqual(
            mm20_script.normalize_search_visual(intent), intent
        )

    def test_pure_staging_intent_normalises_to_empty(self):
        self.assertEqual(
            mm20_script.normalize_search_visual(
                "Animated diagram of the water cycle with text labels"
            ),
            "",
        )
        self.assertEqual(mm20_script.normalize_search_visual(""), "")
        self.assertEqual(mm20_script.normalize_search_visual(None), "")

    def test_parse_package_records_search_visual_and_keeps_intent(self):
        raw = (
            "DOCUMENTARY TITLE: Giants\n"
            "DOCUMENTARY SCRIPT: \"What if a giant jellyfish could "
            "drift? Nomura’s jellyfish can grow as large as an adult "
            "human. What would you like to discover next? Let us know "
            "in the comments!\"\n"
            "WORD COUNT: 24\n"
            "MOOD: wondrous\n"
            "SOURCES & REFERENCES: 1-2 Example (https://example.org)\n"
            "SENTENCE & VISUAL PLAN:\n"
            "1. What if a giant jellyfish could drift?\n"
            "- Source: Example (https://example.org)\n"
            "- Visual: Low-angle underwater shot of a bus-sized jellyfish "
            "silhouette drifting through dark blue water, with a faint "
            "bus-scale shadow for comparison.\n"
            "2. Nomura’s jellyfish can grow as large as an adult human.\n"
            "- Source: Example (https://example.org)\n"
            "- Visual: Split-screen: Nomura’s jellyfish next to an adult "
            "human silhouette for scale.\n"
        )
        package = mm20_script.parse_script_package(raw)
        first, second = package["sentences"][0], package["sentences"][1]
        self.assertEqual(first["visual"], REAL_INTENTS[1])
        self.assertEqual(first["search_visual"], EXPECTED_SEARCH[1])
        self.assertEqual(second["visual"], REAL_INTENTS[6])
        self.assertEqual(second["search_visual"], EXPECTED_SEARCH[6])


class LatinNameQueryTests(unittest.TestCase):
    def test_scientific_names_for_known_species(self):
        self.assertEqual(
            footage_queries.scientific_names_for(
                "Lion’s mane jellyfish can reach a body length of "
                "36 meters"
            ),
            ["Cyanea capillata"],
        )
        self.assertEqual(
            footage_queries.scientific_names_for(
                "Another giant, Nomura’s jellyfish can grow as large "
                "as an adult human"
            ),
            ["Nemopilema nomurai"],
        )
        self.assertEqual(
            footage_queries.scientific_names_for(
                "What if a giant jellyfish as large as a bus could "
                "drift through the deep sea?"
            ),
            ["Stygiomedusa gigantea"],
        )

    def test_research_plan_searches_the_latin_name(self):
        scene = {
            "narration": "Lion’s mane jellyfish can reach a body "
                         "length of 36 meters.",
            "visual_query": "lion’s mane jellyfish",
        }
        plan = footage_queries.build_visual_research_plan(scene)
        entries = footage_queries.queries_from_visual_plan(plan, limit=6)
        queries = [entry["query"] for entry in entries]
        self.assertIn("Cyanea capillata footage", queries)

    def test_build_plan_primary_query_is_filmable_and_latin_follows(self):
        package = {
            "title": "Giants Without Bones",
            "mood": "wondrous",
            "sentences": [
                {
                    "number": 1,
                    "sentence": "What if a giant jellyfish as large as "
                                "a bus could drift?",
                    "source_name": "Example",
                    "source_url": "https://example.org",
                    "visual": REAL_INTENTS[1],
                    "share_with_previous": False,
                },
                {
                    "number": 2,
                    "sentence": "Lion’s mane jellyfish can reach a body "
                                "length of 36 meters.",
                    "source_name": "Example",
                    "source_url": "https://example.org",
                    "visual": REAL_INTENTS[4],
                    "share_with_previous": False,
                },
            ],
            "fact_check": {"status": "pass"},
        }
        script = (
            "What if a giant jellyfish as large as a bus could drift? "
            "Lion’s mane jellyfish can reach a body length of 36 meters. "
            + mm20_script.COMMENT_CTA
        )
        plan = produce.build_plan(script, package=package)
        first, second = plan["scenes"][0], plan["scenes"][1]
        self.assertEqual(first["visual_query"], EXPECTED_SEARCH[1])
        self.assertEqual(first["mm20_visual_intent"], REAL_INTENTS[1])
        self.assertIn("Stygiomedusa gigantea footage",
                      first["visual_queries"])
        self.assertEqual(second["visual_query"], EXPECTED_SEARCH[4])
        self.assertIn("Cyanea capillata footage",
                      second["visual_queries"])

    def test_pre_mm26_package_without_search_visual_is_recomputed(self):
        package = {
            "title": "Giants",
            "mood": "wondrous",
            "sentences": [{
                "number": 1,
                "sentence": "What if a giant jellyfish could drift?",
                "source_name": "Example",
                "source_url": "https://example.org",
                "visual": REAL_INTENTS[6],
                "share_with_previous": False,
            }],
            "fact_check": {"status": "pass"},
        }
        groups = produce.group_sentences(
            ["What if a giant jellyfish could drift?"], package
        )
        self.assertEqual(groups[0]["visual"], REAL_INTENTS[6])
        self.assertEqual(groups[0]["search_visual"], EXPECTED_SEARCH[6])


class PortraitDominanceGateTests(unittest.TestCase):
    """Fix 3(ii): a PASS whose own reason describes a human portrait is
    rejected unless the scene's concrete query asks for a person."""

    def test_portrait_reason_rejected_for_a_jellyfish_scene(self):
        scene = {"visual_query": "Nomura’s jellyfish"}
        reason = (
            "The frames show a close-up of a bearded man, a portrait of "
            "a person filling the frame."
        )
        note = main.portrait_dominance_rejection(
            scene, "Nomura’s jellyfish", reason
        )
        self.assertIsNotNone(note)
        self.assertIn("human_portrait_dominant", note)

    def test_prompt_phrase_triggers_the_gate(self):
        scene = {"visual_query": "giant jellyfish pulsing in deep water"}
        note = main.portrait_dominance_rejection(
            scene, "giant jellyfish",
            "human portrait dominant in all sampled frames",
        )
        self.assertIsNotNone(note)

    def test_portrait_stands_when_the_query_asks_for_a_person(self):
        scene = {"visual_query": "portrait of a fisherman at dawn"}
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "portrait of a fisherman at dawn",
            "A portrait of a man fills the frame.",
        ))
        scene = {"visual_query": "scientist examining a specimen"}
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "scientist examining a specimen",
            "A headshot of the researcher is visible.",
        ))

    def test_ordinary_reasons_are_untouched(self):
        scene = {"visual_query": "tentacles"}
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "tentacles",
            "The frames show long tentacles trailing in the current.",
        ))
        self.assertIsNone(main.portrait_dominance_rejection(
            scene, "tentacles", "",
        ))

    def test_threshold_is_not_lowered(self):
        self.assertGreaterEqual(main.VISION_MIN_CONFIDENCE, 0.72)


def _fake_info(width=1280, height=720, duration=30.0):
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "window": (0.0, duration),
        "segments": [(0.0, duration)],
    }


def _panel_world(count=5):
    scenes = []
    for index in range(count):
        scenes.append({
            "narration": "n",
            "media_file": f"clip{index + 1}.mp4",
            "visual_type": "footage",
            "visual_query": f"subject {index + 1}",
            "visual_verification": {"status": "approved", "confidence": 0.9},
            "mm20_sentence_numbers": [index + 1],
            "sentence_start": index,
        })
    events = [
        {"start": i * 4.0, "end": i * 4.0 + 3.5, "text": "s"}
        for i in range(count)
    ]
    spans = [(i * 4.0, i * 4.0 + 4.0, 4.0) for i in range(count)]
    infos = {scene["media_file"]: _fake_info() for scene in scenes}
    return scenes, spans, events, infos


class PanelDonorWorthinessTests(unittest.TestCase):
    """Fix 4 + the donor half of fix 7."""

    def test_donor_failing_host_verification_never_joins_the_stack(self):
        scenes, spans, events, infos = _panel_world(4)

        def verify(donor, host):
            # clip3 is a portrait/hydra-style mismatch for every host.
            return donor["media_file"] != "clip3.mp4", 0.9

        plan = {"scenes": scenes, "mm20": {"sentence_count": 4}}
        records = produce.assign_panel_layouts(
            plan, spans, events,
            probe=lambda path: infos[path], verify=verify,
        )
        for record in records:
            self.assertNotIn(3, record["donors"])

    def test_group_without_two_worthy_donors_stays_full_frame(self):
        scenes, spans, events, infos = _panel_world(3)

        def verify(donor, host):
            return False, 0.1  # nothing is on-topic for any host

        plan = {"scenes": scenes, "mm20": {"sentence_count": 3}}
        records = produce.assign_panel_layouts(
            plan, spans, events,
            probe=lambda path: infos[path], verify=verify,
        )
        self.assertEqual(records, [])
        self.assertFalse(any("mm20_panels" in s for s in scenes))

    def test_thin_confidence_donor_is_skipped(self):
        scenes, spans, events, infos = _panel_world(4)

        def verify(donor, host):
            if donor["media_file"] == "clip4.mp4":
                return True, 0.60  # below VISION_MIN_CONFIDENCE
            return True, 0.9

        plan = {"scenes": scenes, "mm20": {"sentence_count": 4}}
        records = produce.assign_panel_layouts(
            plan, spans, events,
            probe=lambda path: infos[path], verify=verify,
        )
        for record in records:
            self.assertNotIn(4, record["donors"])

    def test_verdicts_are_cached_per_clip_and_host(self):
        scenes, spans, events, infos = _panel_world(5)
        calls = []

        def verify(donor, host):
            calls.append((donor["media_file"], host["visual_query"]))
            return True, 0.9

        plan = {"scenes": scenes, "mm20": {"sentence_count": 5}}
        produce.assign_panel_layouts(
            plan, spans, events,
            probe=lambda path: infos[path], verify=verify,
        )
        self.assertEqual(len(calls), len(set(calls)))

    def test_non_adjacent_donors_are_preferred(self):
        scenes, spans, events, infos = _panel_world(5)
        plan = {"scenes": scenes, "mm20": {"sentence_count": 5}}
        records = produce.assign_panel_layouts(
            plan, spans, events, probe=lambda path: infos[path]
        )
        first = next(r for r in records if r["scene"] == 1)
        # Scenes 3 and 4 are non-adjacent to scene 1 and both qualify,
        # so the neighbouring scene 2 must not be needed.
        self.assertEqual(first["donors"], [1, 3, 4])
        self.assertFalse(first["adjacent_donor"])

    def test_forced_adjacent_donor_is_recorded_and_warns_in_qc(self):
        scenes, spans, events, infos = _panel_world(3)
        plan = {"scenes": scenes, "mm20": {"sentence_count": 3}}
        records = produce.assign_panel_layouts(
            plan, spans, events, probe=lambda path: infos[path]
        )
        self.assertTrue(records)
        self.assertTrue(any(r["adjacent_donor"] for r in records))
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            captions = Path(tmp) / "captions.ass"
            captions.write_text("", encoding="utf-8")
            gates = produce.mm20_quality_gates(plan, captions)
        checks = {c["check"]: c for c in gates["checks"]}
        panel = checks["mm20_panel_layout_coverage"]
        self.assertEqual(panel["status"], "warn")
        self.assertIn("neighbouring", panel["detail"])


class OverlayGeometryTests(unittest.TestCase):
    """Fix 5(a): text blocks are checked against EACH OTHER now."""

    def test_default_boxes_are_safe_and_disjoint(self):
        self.assertEqual(produce.safe_zone_problems(), [])
        self.assertEqual(produce.overlay_overlap_problems(), [])

    def test_the_mm25_geometry_would_be_caught(self):
        boxes = dict(produce.overlay_style_boxes())
        x0, _y0, x1, _y1 = boxes["chapter"]
        # The MM25 chapter band: MarginV 1152, ending at y=1326 — inside
        # the caption band (1154-1300) yet inside the safe zone.
        boxes["chapter"] = (x0, 1152, x1, 1326)
        problems = produce.overlay_overlap_problems(boxes)
        self.assertTrue(any("chapter" in p for p in problems), problems)
        self.assertTrue(
            any("chapter" in p for p in produce.safe_zone_problems(boxes))
        )

    def test_chapter_band_ends_above_the_caption_band(self):
        boxes = produce.overlay_style_boxes()
        self.assertLess(boxes["chapter"][3], boxes["captions"][1])
        self.assertLess(boxes["sources"][3], boxes["chapter"][1])


class HookCaptionHoldTests(unittest.TestCase):
    """Fix 5(b): sentence 1 is not captioned while the hook shows it."""

    def _word_events(self):
        def marks(words, start, step=0.5):
            return [
                {"text": word, "offset": start + i * step, "duration": 0.4}
                for i, word in enumerate(words)
            ]
        sentence1 = marks(
            [f"w{i}" for i in range(14)], produce.HOOK_OVERLAY_START
        )
        sentence2 = marks(["alpha", "beta", "gamma"], 8.0)
        return [sentence1, sentence2]

    def test_sentence_one_caption_waits_for_the_hook(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(main, "OUT", Path(tmp)):
                count = produce.build_mm20_captions(self._word_events())
                text = (Path(tmp) / "captions.ass").read_text(
                    encoding="utf-8"
                )
        dialogue = [
            line for line in text.splitlines()
            if line.startswith("Dialogue:") and ",Default," in line
        ]
        self.assertEqual(count, len(dialogue))
        starts = [line.split(",")[1] for line in dialogue]
        # No caption starts inside the hook window.
        self.assertTrue(
            all(s >= main.ass_time(produce.HOOK_OVERLAY_END) for s in starts),
            starts,
        )
        # The straddling group of sentence 1 is clamped to the hook end,
        # and sentence 2 is captioned normally.
        self.assertIn(main.ass_time(produce.HOOK_OVERLAY_END), starts)
        self.assertIn(main.ass_time(8.0), starts)


class ChapterTitleTests(unittest.TestCase):
    """Fix 5(c) + the sources-window clamp of fix 5(a)."""

    def test_titles_come_from_narration_not_stage_directions(self):
        sentences = [
            "What if a giant jellyfish as large as a bus could drift "
            "through the deep sea?",
            "According to detikInet, scientists filmed a giant jellyfish "
            "pulsing in deep water near Argentina in early February.",
            "But size is only the first surprise.",
            "Lion’s mane jellyfish can reach a body length of 36 "
            "meters, according to IDN Times.",
            "Their tentacles can sting.",
            "Another giant, Nomura’s jellyfish can grow as large as an "
            "adult human.",
        ] + mm20_script.split_script_sentences(mm20_script.COMMENT_CTA)
        package = {
            "title": "Giants Without Bones",
            "mood": "wondrous",
            "sentences": [
                {
                    "number": index,
                    "sentence": sentence,
                    "source_name": "Example",
                    "source_url": "https://example.org",
                    "visual": REAL_INTENTS[index],
                    "share_with_previous": False,
                }
                for index, sentence in enumerate(sentences[:6], 1)
            ],
            "fact_check": {"status": "pass"},
        }
        script = " ".join(sentences)
        plan = produce.build_plan(script, package=package)
        chapters = plan["chapters"]
        self.assertTrue(chapters)
        titles = [chapter["title"] for chapter in chapters]
        self.assertIn("Lion's Mane Jellyfish", titles)
        for title in titles:
            for word in ("news-style", "split-screen", "footage", "clip",
                         "shot", "overlay", "close-up", "graphic"):
                self.assertNotIn(word, title.lower())
        # No chapter opens on the closing CTA sentences.
        self.assertTrue(
            all(ch["sentence"] <= len(sentences) - 2 for ch in chapters)
        )

    def test_unttitleable_chapter_renders_label_only(self):
        plan = {"chapters": [{"sentence": 2, "title": ""}]}
        events = [
            {"start": i * 5.0, "end": i * 5.0 + 4.0, "text": "x"}
            for i in range(4)
        ]
        lines = produce.chapter_overlay_events(plan, events)
        self.assertEqual(len(lines), 1)
        self.assertIn("CHAPTER 1", lines[0])
        self.assertNotIn(r"\N", lines[0].split(",,", 1)[-1])

    def test_chapter_is_clamped_before_the_sources_plate(self):
        plan = {"chapters": [{"sentence": 3, "title": "The Deep"}]}
        events = [
            {"start": i * 16.0, "end": i * 16.0 + 4.0, "text": "x"}
            for i in range(4)
        ]
        # Chapter starts at 32.0; film is 36.0 long, so the sources
        # plate owns [33.0, 36.0] and the chapter must end at 33.0.
        lines = produce.chapter_overlay_events(
            plan, events, total_duration=36.0
        )
        self.assertEqual(len(lines), 1)
        self.assertIn(main.ass_time(33.0), lines[0])
        # Without the duration the MM25 behaviour (full 3.2s) remains.
        lines = produce.chapter_overlay_events(plan, events)
        self.assertIn(main.ass_time(35.2), lines[0])

    def test_chapter_inside_the_sources_window_is_dropped(self):
        plan = {"chapters": [{"sentence": 4, "title": "Too Late"}]}
        events = [
            {"start": i * 16.0, "end": i * 16.0 + 4.0, "text": "x"}
            for i in range(4)
        ]
        lines = produce.chapter_overlay_events(
            plan, events, total_duration=50.0
        )
        self.assertEqual(lines, [])


def _still_probe(width, height):
    def probe(path):
        return {
            "duration": 10.0,
            "width": width,
            "height": height,
            "aspect_ratio": width / float(max(1, height)),
            "window": (0.0, 10.0),
        }
    return probe


class StillFillTests(unittest.TestCase):
    """Fix 6: landscape stills fill the frame; no blurred letterbox."""

    def test_landscape_still_gets_the_cover_crop(self):
        plan = {"scenes": [{
            "media_file": "wide.jpg", "visual_type": "reference_image",
            "narration": "one",
        }]}
        edit = editor.plan_shots(
            plan, [(0.0, 6.0, 6.0)], probe=_still_probe(1920, 1080),
            fps=30, width=1080, height=1920,
        )
        shot = edit["shots"][0]
        self.assertEqual(shot["kind"], "reference_image")
        self.assertEqual(shot["fill"], editor.COVER_MODE)
        graph = editor.footage_shot_filter(
            shot, width=1080, height=1920, fps=30
        )
        self.assertNotIn("gblur", graph)

    def test_portrait_still_keeps_the_fit_treatment(self):
        plan = {"scenes": [{
            "media_file": "tall.jpg", "visual_type": "reference_image",
            "narration": "one",
        }]}
        edit = editor.plan_shots(
            plan, [(0.0, 6.0, 6.0)], probe=_still_probe(900, 1600),
            fps=30, width=1080, height=1920,
        )
        self.assertEqual(edit["shots"][0]["fill"], editor.FIT_MODE)

    def test_render_still_shot_honours_the_planned_fill(self):
        import tempfile
        from pathlib import Path
        commands = []

        def capture(command):
            commands.append(" ".join(str(p) for p in command))

        with tempfile.TemporaryDirectory() as tmp:
            still = Path(tmp) / "still.jpg"
            still.write_bytes(b"fake-image")
            base = {"index": 1, "duration": 3.0, "source": str(still),
                    "motion": "push_in", "punch_in": 1.0}
            editor.render_still_shot(
                dict(base, fill=editor.COVER_MODE),
                str(Path(tmp) / "cover.mp4"), run_command=capture,
            )
            editor.render_still_shot(
                dict(base), str(Path(tmp) / "fit.mp4"),
                run_command=capture,
            )
        self.assertNotIn("gblur", commands[0])
        self.assertIn("gblur", commands[1])


def _approved_scene(numbers, media, confidence, **extra):
    scene = {
        "narration": "n",
        "media_file": media,
        "visual_type": "footage",
        "visual_verification": {
            "status": "approved", "confidence": confidence,
        },
        "mm20_sentence_numbers": numbers,
        "sentence_start": numbers[0] - 1,
    }
    scene.update(extra)
    return scene


class HookSwapAdjacencyTests(unittest.TestCase):
    """Fix 7 (hook swap): never park a clip beside its other holder."""

    def test_swap_skips_the_candidate_beside_a_reuse_holder(self):
        # The MM25 film's exact failure: scene 4 reused scene 1's clip,
        # and the swap moved that clip into scene 3 — scenes 3 and 4
        # then showed the same jellyfish back to back.
        plan = {"scenes": [
            _approved_scene([1], "one.mp4", 0.80),
            _approved_scene([2], "two.mp4", 0.85),
            _approved_scene([3], "three.mp4", 0.95),
            _approved_scene([4], "one-copy.mp4", 0.90,
                            reused_footage_from_scene=1),
        ], "mm20": {}}
        record = produce.apply_hook_swap(plan)
        self.assertIsNotNone(record)
        self.assertEqual(record["from_group"], 2)
        self.assertFalse(record["adjacent"])
        self.assertEqual(plan["scenes"][0]["media_file"], "two.mp4")
        self.assertEqual(plan["scenes"][2]["media_file"], "three.mp4")

    def test_forced_adjacent_swap_is_recorded(self):
        plan = {"scenes": [
            _approved_scene([1], "one.mp4", 0.80),
            _approved_scene([2], "two.mp4", 0.95),
            _approved_scene([3], "one-copy.mp4", 0.90,
                            reused_footage_from_scene=1),
        ], "mm20": {}}
        record = produce.apply_hook_swap(plan)
        self.assertIsNotNone(record)
        self.assertTrue(record["adjacent"])


class AdjacentReuseGateTests(unittest.TestCase):
    def _gates(self, plan):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            captions = Path(tmp) / "captions.ass"
            captions.write_text("", encoding="utf-8")
            gates = produce.mm20_quality_gates(plan, captions)
        return {c["check"]: c for c in gates["checks"]}

    def test_adjacent_reuse_warns_and_clean_plan_passes(self):
        dirty = {"scenes": [
            _approved_scene([1], "a.mp4", 0.9),
            _approved_scene([2], "a2.mp4", 0.9,
                            reused_footage_from_scene=1),
        ], "mm20": {}}
        checks = self._gates(dirty)
        self.assertEqual(
            checks["mm20_no_adjacent_clip_reuse"]["status"], "warn"
        )
        clean = {"scenes": [
            _approved_scene([1], "a.mp4", 0.9),
            _approved_scene([2], "b.mp4", 0.9),
        ], "mm20": {}}
        checks = self._gates(clean)
        self.assertEqual(
            checks["mm20_no_adjacent_clip_reuse"]["status"], "pass"
        )


class PanelMetricTests(unittest.TestCase):
    """The panel-aware companion metric for picture_changes."""

    def _sample(self, time, rows):
        signature = b"".join(bytes([value] * 8) for value in rows)
        return {"time": time, "mean": 100.0, "signature": signature}

    def test_frozen_panels_do_not_count_as_repetition(self):
        # Panel 0 (rows 0-1) drifts gently — 3 luma steps per byte,
        # above the duplicate threshold on its own rows — while the
        # frozen panels' rows (2-7) never change. Averaged over the
        # whole frame the same motion reads as a repeat (0.75 < 2.5);
        # on the active panel it does not (3.0 > 2.5). That gap is the
        # MM25 film's 50% adjacent-duplicate reading.
        samples = [
            self._sample(0.0, [10, 10, 50, 50, 50, 50, 50, 50]),
            self._sample(2.0, [13, 13, 50, 50, 50, 50, 50, 50]),
            self._sample(4.0, [16, 16, 50, 50, 50, 50, 50, 50]),
        ]
        windows = [(0.0, 6.0, 0)]
        ratio, pairs = qc_module.panel_active_duplicate_ratio(
            samples, windows
        )
        self.assertEqual(pairs, 2)
        self.assertEqual(ratio, 0.0)
        review = qc_module.analyze_frame_samples(samples, duration=6.0)
        self.assertEqual(review["duplicate_ratio"], 1.0)

    def test_a_frozen_active_panel_is_caught(self):
        samples = [
            self._sample(0.0, [10, 10, 50, 50, 50, 50, 50, 50]),
            self._sample(2.0, [10, 10, 200, 200, 200, 200, 200, 200]),
        ]
        ratio, pairs = qc_module.panel_active_duplicate_ratio(
            samples, [(0.0, 4.0, 0)]
        )
        self.assertEqual((ratio, pairs), (1.0, 1))

    def test_no_windows_no_metric(self):
        samples = [self._sample(0.0, [10] * 8)]
        self.assertEqual(
            qc_module.panel_active_duplicate_ratio(samples, []),
            (None, 0),
        )

    def test_windows_come_from_plan_and_timeline(self):
        plan = {"scenes": [
            {"narration": "a"},
            {"narration": "b", "mm20_panels": {"windows": [
                {"start": 1.0, "end": 4.0, "panel": 2},
            ]}},
        ]}
        timeline = {"video": [
            {"scene": 1, "start": 0.0}, {"scene": 2, "start": 10.0},
        ]}
        self.assertEqual(
            qc_module.panel_windows_for_qc(plan, timeline),
            [(11.0, 14.0, 2)],
        )


if __name__ == "__main__":
    unittest.main()
