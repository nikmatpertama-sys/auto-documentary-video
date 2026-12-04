"""Chapter removal tests (MM32).

The micro-chapter overlays (MM25), their auto-derivation, the operator
chapters.json input, the chapter_hit SFX cue in Fase B plans and the
chapter QC check were all REMOVED on the user's explicit order — "gada
yg nyuruh" (nobody asked for chapters). This file, which used to pin
the chapter grammar, now pins the removal so the furniture cannot
creep back in unnoticed:

- produce exposes no chapter machinery and build_plan emits no
  "chapters" key and accepts no chapters argument;
- a Fase B plan (which never carries chapters) yields no chapter_hit
  SFX events — the soft sub hit now belongs to the fact pops;
- the shared monolith machinery in main.py is deliberately NOT
  deleted: sfx_event_list still honours chapter_starts for monolith
  plans, and reference_style's chapter-era helpers are untouched.
  The removal is scoped to the Fase B path, per the round brief.
"""

import inspect
import unittest

import main
import produce


class ProduceChapterRemovalTests(unittest.TestCase):
    def test_no_chapter_api_remains(self):
        for name in (
            "load_chapters", "derive_chapters", "chapter_overlay_events",
            "_chapter_title", "_titlecase",
        ):
            self.assertFalse(hasattr(produce, name), name)
        for constant in (
            "CHAPTER_FONT_SIZE", "CHAPTER_MARGIN_V", "CHAPTER_SECONDS",
            "AUTO_CHAPTER_MIN_SENTENCES",
        ):
            self.assertFalse(hasattr(produce, constant), constant)

    def test_produce_entry_points_take_no_chapters(self):
        self.assertNotIn(
            "chapters", inspect.signature(produce.build_plan).parameters
        )
        self.assertNotIn(
            "chapters",
            inspect.signature(produce.run_produce_phase).parameters,
        )

    def test_no_chapter_style_or_events(self):
        style_lines = "\n".join(produce._ass_style_lines())
        self.assertNotIn("Style: Chapter", style_lines)
        boxes = produce.overlay_style_boxes()
        self.assertNotIn("chapter", boxes)
        self.assertIn("fact_pop", boxes)


class FaseBSfxRemovalTests(unittest.TestCase):
    def test_faseb_shaped_plan_has_no_chapter_hits(self):
        # A Fase B plan carries fact pops, never chapters: its SFX list
        # has fact_hit cues and no chapter_hit.
        events = main.sfx_event_list(
            60.0, [0.0, 20.0, 40.0],
            closing_start=57.0, fact_starts=[12.5],
        )
        kinds = [event["kind"] for event in events]
        self.assertNotIn("chapter_hit", kinds)
        self.assertIn("fact_hit", kinds)

    def test_monolith_chapter_support_is_kept_shared_code(self):
        # The deliberate scoping decision: main's chapter machinery is
        # shared with the monolith and stays; only Fase B stopped
        # feeding it.
        events = main.sfx_event_list(
            60.0, [0.0, 20.0], chapter_starts=[20.0],
        )
        kinds = [event["kind"] for event in events]
        self.assertIn("chapter_hit", kinds)


if __name__ == "__main__":
    unittest.main()
