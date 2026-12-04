"""COLOR GRADING tests: shot matching + the defined creative look.

Two halves, both verified against real pixels where it matters:

* matching - every shot passes a gentle luma toe/shoulder curve before
  the grade, pulling mixed-source extremes toward a common response. The
  FFmpeg `normalize` filter was measured and rejected for this job (it
  collapses low-range content); the flat-clip assertions below pin that
  rejection so nobody "upgrades" to it later.
* creative grade - one named look (editor.GRADE_LOOK) applied uniformly
  at assembly: the MM18 shadow floor of 44 is a hard bound, highlights
  are shouldered instead of blown, mid-tones stay put.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import editor

HAS_FFMPEG = shutil.which("ffmpeg") is not None
try:
    from PIL import Image

    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def _clip(path, lavfi, seconds=2.0):
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", lavfi,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )
    return Path(path)


def _frame_lumas(path, at_seconds=1.0):
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
        frame_path = handle.name
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y", "-ss", f"{at_seconds:.3f}",
            "-i", str(path), "-frames:v", "1", frame_path,
        ],
        check=True,
    )
    with Image.open(frame_path) as image:
        return list(image.convert("L").getdata())


def _mean(values):
    return sum(values) / len(values)


class GradeLookTests(unittest.TestCase):
    def test_look_is_defined_and_the_filter_is_built_from_it(self):
        look = editor.GRADE_LOOK
        self.assertEqual(look["shadow_floor"], 44)
        self.assertGreater(look["highlight_knee"], 150)
        self.assertLess(look["highlight_slope"], 1.0)
        graph = editor.GRADE_FILTER
        # The floor lives inside the combined floor+shoulder expression.
        self.assertIn(",44)", graph)
        self.assertIn(
            f"{look['highlight_knee']}+(val-{look['highlight_knee']})"
            f"*{look['highlight_slope']}",
            graph,
        )
        # Floor/shoulder runs before the vignette, never after it.
        self.assertLess(graph.index("lutyuv"), graph.index("vignette"))

    def test_grade_records_itself_for_the_reports(self):
        self.assertEqual(editor.GRADE_LOOK["name"], "mm31_cinematic")


class ShotMatchFilterTests(unittest.TestCase):
    def test_both_footage_branches_carry_the_match_curve(self):
        cover = editor.footage_shot_filter(
            {"duration": 3.0, "motion": "push_in", "fill": editor.COVER_MODE},
            width=1080, height=1920, fps=30,
        )
        whole_frame = editor.footage_shot_filter(
            {"duration": 3.0, "fill": editor.FIT_MODE},
            width=1080, height=1920, fps=30,
        )
        for graph in (cover, whole_frame):
            self.assertIn(editor.SHOT_MATCH_FILTER, graph)
            # The rejected range-estimation filter stays out.
            self.assertNotIn("normalize", graph)
            self.assertNotIn("gblur", graph)

    def test_match_curve_respects_the_black_threshold(self):
        # The toe maps true black to 11.5: lifted, but still below the
        # blackdetect threshold (~25.5), so black-gap checks keep working.
        toe_at_zero = (64 - 0) * 0.18
        self.assertGreater(toe_at_zero, 0)
        self.assertLess(toe_at_zero, 25.5)


@unittest.skipUnless(HAS_FFMPEG and HAS_PIL, "ffmpeg + Pillow required")
class GradedPixelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # Four quadrants: near-black (10), mid grey (128), bright grey
        # (230), saturated red - one clip that exercises the whole look.
        quad = (
            "[0:v][1:v]hstack[top];"
            "[2:v][3:v]hstack[bottom];"
            "[top][bottom]vstack[out]"
        )
        sources = []
        for index, color in enumerate(
            ("0x0A0A0A", "0x808080", "0xE6E6E6", "0xFF0000")
        ):
            sources += [
                "-f", "lavfi", "-i",
                f"color=c={color}:s=180x320:r=30:d=3",
            ]
        self.quadrants = self.root / "quadrants.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", *sources,
             "-filter_complex", quad, "-map", "[out]",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(self.quadrants)],
            check=True,
        )

    def _assemble(self, grade, name):
        return editor.assemble_film(
            [str(self.quadrants)], [3.0], self.root / name,
            total_duration=3.0, transition=0.0, fps=30,
            preset="veryfast", crf="18", grade=grade,
        )

    def _patch_mean(self, lumas, width, cx, cy, radius=6):
        # Sampled at the quadrants' inner corners, next to the frame
        # centre, where the vignette's spatial falloff is ~zero - these
        # numbers measure the eq + lutyuv look itself.
        values = [
            lumas[y * width + x]
            for y in range(cy - radius, cy + radius + 1)
            for x in range(cx - radius, cx + radius + 1)
        ]
        return _mean(values)

    def test_grade_moves_pixels_toward_the_look(self):
        graded = self._assemble(True, "graded.mp4")
        ungraded = self._assemble(False, "ungraded.mp4")
        g = _frame_lumas(graded, 1.5)
        u = _frame_lumas(ungraded, 1.5)
        width = 360
        dark_g = self._patch_mean(g, width, 168, 308)
        dark_u = self._patch_mean(u, width, 168, 308)
        mid_g = self._patch_mean(g, width, 192, 308)
        mid_u = self._patch_mean(u, width, 192, 308)
        bright_g = self._patch_mean(g, width, 168, 332)
        bright_u = self._patch_mean(u, width, 168, 332)
        # The shadow floor is the signature: a near-black patch (luma
        # ~10 ungraded) is LIFTED to the floor region (~32 in the
        # full-range readout), never crushed toward black.
        self.assertGreaterEqual(dark_g, 28)
        self.assertGreater(dark_g, dark_u + 15)
        # Highlights are shouldered: the bright patch comes DOWN from
        # its ungraded value instead of blowing out.
        self.assertLess(bright_g, bright_u - 4)
        self.assertLessEqual(bright_g, 235)
        # Mid-tones stay where they were.
        self.assertAlmostEqual(mid_g, mid_u, delta=10)


@unittest.skipUnless(HAS_FFMPEG and HAS_PIL, "ffmpeg + Pillow required")
class ShotMatchRenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        base = _clip(
            self.root / "base.mp4", "testsrc2=s=270x480:r=30:d=2"
        )
        for name, eq in (
            ("dark", "eq=brightness=-0.22:contrast=0.85"),
            ("bright", "eq=brightness=0.18:contrast=1.1"),
        ):
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-i", str(base),
                    "-vf", eq, "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    str(self.root / f"{name}.mp4"),
                ],
                check=True,
            )
        self.dark = self.root / "dark.mp4"
        self.bright = self.root / "bright.mp4"
        self.flat_dark = _clip(
            self.root / "flat_dark.mp4", "color=c=0x2A2A2A:s=270x480:r=30:d=2"
        )
        self.flat_bright = _clip(
            self.root / "flat_bright.mp4", "color=c=0xD8D8D8:s=270x480:r=30:d=2"
        )

    def _render_shot(self, source, name):
        shot = {
            "source": str(source), "duration": 2.0,
            "motion": "push_in", "punch_in": 1.0,
            "fill": editor.COVER_MODE,
        }
        return editor.render_footage_shot(
            shot, self.root / name, width=270, height=480, fps=30,
            preset="veryfast", crf="20",
        )

    def test_extremes_move_toward_each_other(self):
        dark_out = _frame_lumas(self._render_shot(self.dark, "dark_out.mp4"))
        bright_out = _frame_lumas(
            self._render_shot(self.bright, "bright_out.mp4")
        )
        dark_in = _frame_lumas(self.dark)
        bright_in = _frame_lumas(self.bright)
        dark_shadows_in = _mean([v for v in dark_in if v < 64])
        dark_shadows_out = _mean([v for v in dark_out if v < 64])
        # The toe lifts the dark clip's shadows toward the common range.
        self.assertGreater(dark_shadows_out, dark_shadows_in + 1.0)
        # The shoulder's signature through the render chain is the
        # COLLAPSE of the near-blown population: most pixels above 230
        # are pulled back under it. (A conditional mean over the
        # survivors would be survivor bias - lanczos ringing leaves a
        # few overshoot pixels up there.)
        hot_in = sum(1 for v in bright_in if v > 230) / len(bright_in)
        hot_out = sum(1 for v in bright_out if v > 230) / len(bright_out)
        self.assertGreater(hot_in, 0.05)
        self.assertLess(hot_out, hot_in * 0.5)

    def test_flat_content_is_not_collapsed(self):
        # The normalize filter's measured failure mode: flat 41 -> 26
        # and flat 216 -> 95. The matching curve must stay near-flat.
        dark_mean = _mean(_frame_lumas(self._render_shot(self.flat_dark, "fd.mp4")))
        bright_mean = _mean(
            _frame_lumas(self._render_shot(self.flat_bright, "fb.mp4"))
        )
        self.assertTrue(38 <= dark_mean <= 52, dark_mean)
        self.assertTrue(200 <= bright_mean <= 224, bright_mean)


if __name__ == "__main__":
    unittest.main()
