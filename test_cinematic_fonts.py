"""MM25 regression tests: cinematic typography replaces DejaVu in ASS styles.

User verdict on run 47237740446: the font was not aesthetic/cinematic —
every ASS style named DejaVu Sans. MM25 bundles two SIL OFL 1.1 families
in fonts/ (Inter for captions, Oswald for display overlays) and points
every ASS style at them, per the distillation in the goal's
hidden_files/mm25-cinematic-distillation.md.
"""

import unittest
from pathlib import Path

import produce
import reference_style

REPO = Path(__file__).resolve().parent


class BundledFontTests(unittest.TestCase):
    def test_font_files_and_licences_are_bundled(self):
        for name in (
            "Inter-Regular.ttf", "Inter-Bold.ttf",
            "Oswald-Regular.ttf", "Oswald-Bold.ttf",
            "OFL-Inter.txt", "OFL-Oswald.txt",
        ):
            path = REPO / "fonts" / name
            self.assertTrue(path.is_file(), f"fonts/{name} is missing")
            self.assertGreater(path.stat().st_size, 1000)

    def test_licences_are_the_sil_open_font_licence(self):
        for name in ("OFL-Inter.txt", "OFL-Oswald.txt"):
            text = (REPO / "fonts" / name).read_text(encoding="utf-8")
            self.assertIn("SIL Open Font License", text)


class AssStyleFontTests(unittest.TestCase):
    def test_monolith_caption_header_uses_inter(self):
        header = reference_style.caption_ass_header({"font_size": 60})
        default = next(
            line for line in header if line.startswith("Style: Default,")
        )
        self.assertIn(",Inter,", default)
        self.assertNotIn("DejaVu", default)

    def test_hook_style_uses_oswald(self):
        line = reference_style.hook_style_line({"font_size": 60})
        self.assertIn(",Oswald,", line)
        self.assertNotIn("DejaVu", line)

    def test_hook_event_fades_in_and_out(self):
        event = reference_style.format_hook_event(
            "What if the sea had giants?", {"uppercase": False}
        )
        self.assertIn(r"{\fad(300,300)}", event)

    def test_mm20_styles_use_the_new_faces(self):
        lines = produce._ass_style_lines()
        by_name = {}
        for line in lines:
            if line.startswith("Style: "):
                by_name[line.split(",", 1)[0]] = line
        self.assertIn(",Inter,", by_name["Style: Default"])
        # MM32: the Chapter style is gone with the chapters; its
        # replacement, the FactPop style, is the Oswald display face.
        self.assertIn(",Oswald,", by_name["Style: FactPop"])
        self.assertNotIn("Style: Chapter", by_name)
        self.assertIn(",Inter,", by_name["Style: Sources"])
        for line in by_name.values():
            self.assertNotIn("DejaVu", line)

    def test_sources_plate_heading_uses_display_face(self):
        plan = {"mm20": {"sources": [{"name": "Wikimedia Commons",
                                       "url": "https://example.org"}]}}
        event = produce.sources_overlay_event(plan, 60.0)
        self.assertIsNotNone(event)
        self.assertIn(r"{\fnOswald\b1}SOURCES{\r}", event)

    def test_copyright_report_names_the_new_fonts(self):
        report = reference_style.build_copyright_report({}, "en", "Edge TTS")
        self.assertIn("Inter", report["font"]["family"])
        self.assertIn("Oswald", report["font"]["family"])
        self.assertIn("Open Font License", report["font"]["license"])


def _bold_field(style_line):
    # ASS style fields: 0 "Style: Name", 1 font, 2 size, 3-6 colours,
    # 7 Bold (-1 = bold, 0 = regular weight).
    return style_line.split(",")[7]


class CaptionWeightTests(unittest.TestCase):
    """MM27: captions render in Inter Regular — the user found the bold
    subtitle weight too heavy ("gak terlalu tebel"). Size, outline and
    safe-zone position are unchanged; Oswald display styles stay bold."""

    def test_monolith_default_caption_is_not_bold(self):
        header = reference_style.caption_ass_header({"font_size": 60})
        default = next(
            line for line in header if line.startswith("Style: Default,")
        )
        self.assertIn(",Inter,", default)
        self.assertEqual(_bold_field(default), "0")

    def test_mm20_caption_styles_are_regular_display_stays_bold(self):
        lines = produce._ass_style_lines()
        by_name = {}
        for line in lines:
            if line.startswith("Style: "):
                by_name[line.split(",", 1)[0]] = line
        self.assertEqual(_bold_field(by_name["Style: Default"]), "0")
        self.assertEqual(_bold_field(by_name["Style: Sources"]), "0")
        # MM32: FactPop inherits the display styles' bold weight.
        self.assertEqual(_bold_field(by_name["Style: FactPop"]), "-1")
        hook_name = "Style: " + reference_style.HOOK_STYLE_NAME
        self.assertEqual(_bold_field(by_name[hook_name]), "-1")


if __name__ == "__main__":
    unittest.main()
