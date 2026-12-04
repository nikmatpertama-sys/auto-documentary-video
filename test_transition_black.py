"""MM18 regression tests: assembly-born black frames and the refined luma gate.

Run #169 (the first production run with MM17's editing) died at the picture
master: the fail-fast black check found a 5.77-7.23s black stretch exactly
where scene 1 hands over to scene 2, while every per-segment check had
passed. Reproduced locally with two solid segments, the mechanism is not
the cross-fade: a plain xfade and the ungraded assembly are both clean.
The shared grade is the culprit - its eq contrast pivots at mid-grey and
pushes shadows down (luma 41 in, 36 out), so borderline-dark footage that
passed its segment check ungraded is crushed under blackdetect's
threshold (pix_th 0.10 measures black at luma ~38) only once the grade is
applied at assembly. These tests pin the fix: the grade floors shadows,
a transition longer than a segment is shortened instead of padded, and
transition frames are real blends of the two segments.

Run #169's log also showed the MM17 luma gate rejecting clips that are
uniformly dark (every sample at mean Y ~16: a night interior, not a black
stretch). The gate now rejects only true black frames and the
black-stretch pattern, and leaves uniformly dark clips to the providers.
"""

import io as io_module
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import editor
import main


def _solid_clip(path, color, seconds, size="360x640", fps=30):
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s={size}:r={fps}:d={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )
    return Path(path)


def _frame_rgb(path, at_seconds):
    from PIL import Image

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
        return image.convert("RGB").getpixel((8, 8))


class GradedAssemblyBlackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # Production shape from run #169: scene 1 is 5.77s of visual, then
        # scene 2. Pure blue's stored luma is 41 - visible, above
        # blackdetect's threshold, and exactly inside the grade's crush
        # zone (it leaves an unfloored eq contrast at 36).
        self.red = _solid_clip(self.root / "seg_red.mp4", "red", 5.77)
        self.blue = _solid_clip(self.root / "seg_blue.mp4", "blue", 14.00)

    def _assemble(self, files, durations, total, name="master.mp4", transition=0.30):
        return editor.assemble_film(
            [str(item) for item in files],
            durations,
            self.root / name,
            total_duration=total,
            transition=transition,
            fps=30,
            preset="veryfast",
            crf="18",
            grade=True,
        )

    def test_grade_cannot_crush_a_borderline_segment_into_a_black_stretch(self):
        master = self._assemble(
            [self.red, self.blue], [5.77, 14.00], 5.77 + 14.00 - 0.30
        )
        # The exact fail-fast check that killed run #169 at the master.
        main._assert_no_black_gap(str(master), "Picture master")
        spans = [
            span for span in main.footage_black_spans(str(master))
            if span[1] - span[0] >= 0.5
        ]
        self.assertEqual(spans, [])

    def test_transition_frames_blend_the_two_segments(self):
        master = self._assemble(
            [self.red, self.blue], [5.77, 14.00], 5.77 + 14.00 - 0.30
        )
        # Middle of the cross-fade (offset 5.47 + half the 0.30s fade):
        # a real mix of both pictures, never a black or padded frame.
        red, _green, blue = _frame_rgb(master, 5.47 + 0.15)
        self.assertGreater(red, 30)
        self.assertGreater(blue, 30)
        # Just after the fade, scene 2's own picture is on screen.
        red, _green, blue = _frame_rgb(master, 6.50)
        self.assertGreater(blue, red + 40)

    def test_a_segment_shorter_than_the_transition_shortens_the_fade(self):
        short = _solid_clip(self.root / "seg_short.mp4", "white", 0.20)
        long = _solid_clip(self.root / "seg_long.mp4", "yellow", 4.00)
        master = self._assemble(
            [short, long], [0.20, 4.00], 4.00, name="master_short.mp4"
        )
        # The fade is clamped to the short segment (0.20s), so the film is
        # 0.20 + 4.00 - 0.20 long and no black padding fills the window.
        duration = main.ffprobe_duration(str(master))
        self.assertAlmostEqual(duration, 4.00, delta=0.15)
        main._assert_no_black_gap(str(master), "Picture master")


class RefinedLumaGateTests(unittest.TestCase):
    def _jpeg(self, value):
        from PIL import Image

        buffer = io_module.BytesIO()
        Image.new("RGB", (64, 64), (value, value, value)).save(
            buffer, format="JPEG"
        )
        return buffer.getvalue()

    def _verify(self, frames):
        return main.verify_footage_visually(
            "unused.mp4",
            {"visual_query": "tower interior", "narration": "Inside the tower."},
            "tower interior",
            frames_override=frames,
        )

    def test_uniformly_dark_clip_is_left_to_the_providers(self):
        # Run #169, scenes 4/5: every sample at mean Y ~16 - a dark
        # interior, not a black stretch. No frame is true black and none
        # is bright, so the local gate must not decide; the provider does.
        frames = [self._jpeg(16) for _ in range(5)]
        with mock.patch.object(main, "GROQ_KEYS", ["unit-test-key"]), \
                mock.patch.object(
                    main,
                    "_verify_with_openai_compatible_vision",
                    return_value=(True, 0.9, "dark interior matches"),
                ) as verify:
            relevant, confidence, _reason, provider = self._verify(frames)
        self.assertTrue(verify.called)
        self.assertTrue(relevant)
        self.assertEqual(confidence, 0.9)
        self.assertTrue(provider.startswith("Groq"))

    def test_near_black_frame_beside_bright_frames_is_a_black_stretch(self):
        frames = [
            self._jpeg(16), self._jpeg(210), self._jpeg(16),
            self._jpeg(190), self._jpeg(16),
        ]
        with mock.patch.object(main, "GROQ_KEYS", ["unit-test-key"]), \
                mock.patch.object(
                    main, "_verify_with_openai_compatible_vision"
                ) as verify:
            relevant, confidence, reason, provider = self._verify(frames)
        self.assertFalse(verify.called)
        self.assertFalse(relevant)
        self.assertEqual(confidence, 0.0)
        self.assertIn("black_stretch", reason)
        self.assertEqual(provider, "Local luma gate")

    def test_a_true_black_frame_rejects_even_without_a_bright_frame(self):
        frames = [self._jpeg(16), self._jpeg(5), self._jpeg(16)]
        relevant, confidence, reason, provider = self._verify(frames)
        self.assertFalse(relevant)
        self.assertEqual(confidence, 0.0)
        self.assertIn("near_black_frame", reason)
        self.assertEqual(provider, "Local luma gate")


if __name__ == "__main__":
    unittest.main()
