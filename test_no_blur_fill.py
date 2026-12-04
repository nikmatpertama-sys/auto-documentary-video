"""Tests for MM30: the blurred fit fill is gone from the Fase B render path.

MM11 introduced the whole-frame "fit" treatment — the complete picture
floated at 96% over a blurred copy of itself — so wide material was
neither cropped nor letterboxed in black. The user rejected it on the
MM27 jellyfish film's successor review: the blur background is
distracting and un-cinematic ("ganggu dan bikin ga cinematic, jadi
aneh"). MM26 had already moved landscape stills to the full-bleed cover
crop; MM30 finishes the job:

* whole-frame footage now renders as a full-bleed cover whose 9:16
  window pans slowly across the full source width (every part of the
  wide frame is shown in turn — no blur, no letterbox);
* stills of every orientation (portrait, square, unknown dimensions)
  and stills carrying no planned fill render with the full-bleed cover;
* no filter graph the Fase B path builds may contain ``gblur``.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import editor

HAS_FFMPEG = shutil.which("ffmpeg") is not None


def _probe(duration=10.0, width=1920, height=1080):
    def probe(path):
        return {
            "duration": duration,
            "width": width,
            "height": height,
            "aspect_ratio": width / float(max(1, height)),
            "window": (0.0, duration),
        }
    return probe


def _plan(scenes, spans, probe=None):
    return editor.plan_shots(
        {"scenes": scenes}, spans, probe=probe or _probe(), fps=30,
        width=1080, height=1920,
    )


WHOLE_FRAME = {
    "mode": "whole_frame_fit_9x16",
    "points": [],
}


class WholeFramePanTests(unittest.TestCase):
    """(i) Whole-frame footage: cover + horizontal pan, never blur."""

    def _whole_frame_edit(self, span=(0.0, 6.0, 6.0), plan_extra=None):
        reframe = dict(WHOLE_FRAME)
        if plan_extra:
            reframe.update(plan_extra)
        return _plan(
            [{
                "media_file": "wide.mp4",
                "narration": "one",
                "smart_vertical_reframe": reframe,
            }],
            [span],
        )

    def test_whole_frame_shot_pans_across_the_source_without_blur(self):
        edit = self._whole_frame_edit()
        shot = edit["shots"][0]
        self.assertEqual(shot["fill"], editor.FIT_MODE)
        # MM32: the plan assigns moves by grammar (this shot is the
        # hook push-in); the pan graph shape is pinned by forcing the
        # pan move the MM30 tests were written for.
        shot["motion"] = "pan_right"
        graph = editor.footage_shot_filter(shot, width=1080, height=1920, fps=30)
        self.assertNotIn("gblur", graph)
        self.assertNotIn("overlay", graph)
        # The window is the cover canvas, and its x position is animated
        # by frame number: a pan, not a static crop.
        self.assertIn("crop=1216:2160", graph)
        self.assertIn("min(1,n/", graph)
        self.assertIn("zoompan", graph)

    def test_the_pan_defaults_to_a_full_left_to_right_traverse(self):
        # whole_frame_fit_plan carries no tracking points, so the shot
        # itself stores no endpoints and the render pans the whole
        # travel deterministically from the left edge to the right.
        edit = self._whole_frame_edit()
        shot = edit["shots"][0]
        self.assertNotIn("pan_from", shot)
        self.assertNotIn("pan_to", shot)
        shot["motion"] = "pan_right"  # MM32: see the pan test above.
        graph = editor.footage_shot_filter(shot, width=1080, height=1920, fps=30)
        self.assertIn("(0.0000+(1.0000-0.0000)*min(1,n/", graph)

    def test_the_pan_follows_plan_points_when_the_plan_has_them(self):
        edit = self._whole_frame_edit(
            span=(0.0, 2.0, 2.0),
            plan_extra={
                "points": [{"x": 0.8, "t": 0.0}, {"x": 0.2, "t": 1.5}],
            },
        )
        self.assertEqual(len(edit["shots"]), 1)
        shot = edit["shots"][0]
        self.assertAlmostEqual(shot["pan_from"], 0.8, places=3)
        self.assertAlmostEqual(shot["pan_to"], 0.2, places=3)
        shot["motion"] = "pan_left"  # MM32: endpoints drive either pan.
        graph = editor.footage_shot_filter(shot, width=1080, height=1920, fps=30)
        self.assertIn("(0.8000+(0.2000-0.8000)*min(1,n/", graph)
        self.assertNotIn("gblur", graph)

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg required for the render check")
    def test_the_rendered_pan_actually_traverses_the_frame(self):
        # String assertions alone are not enough for an animated crop:
        # the pan expression must move the window in the real render.
        # A half-red/half-blue source makes the traverse directly
        # observable at the centre pixel.
        def run(*args):
            subprocess.run(args, check=True, capture_output=True)

        def centre_pixel(video, stamp, tmp):
            frame = Path(tmp) / f"frame_{stamp}.png"
            run("ffmpeg", "-y", "-ss", str(stamp), "-i", str(video),
                "-frames:v", "1", str(frame))
            result = subprocess.run(
                ["ffmpeg", "-i", str(frame), "-vf",
                 "crop=8:8:536:956,scale=1:1,format=rgb24",
                 "-f", "rawvideo", "-"],
                capture_output=True,
            )
            return tuple(result.stdout[:3])

        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "halves.mp4"
            run("ffmpeg", "-y",
                "-f", "lavfi", "-i", "color=c=red:size=960x1080:rate=30:duration=6",
                "-f", "lavfi", "-i", "color=c=blue:size=960x1080:rate=30:duration=6",
                "-filter_complex", "[0][1]hstack",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip))
            out = Path(tmp) / "pan.mp4"
            editor.render_footage_shot(
                {"index": 1, "duration": 3.0, "source": str(clip),
                 "in_point": 0.0, "speed": 1.0, "motion": "pan_right",
                 "punch_in": 1.0, "fill": editor.FIT_MODE},
                str(out),
            )
            first = centre_pixel(out, 0.1, tmp)
            last = centre_pixel(out, 2.9, tmp)
        self.assertGreater(first[0], 200)  # red half at the start
        self.assertLess(first[2], 60)
        self.assertGreater(last[2], 200)  # blue half by the end
        self.assertLess(last[0], 60)

    def test_render_command_for_a_whole_frame_shot_has_no_blur(self):
        commands = []

        def capture(command):
            commands.append(" ".join(str(part) for part in command))

        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "wide.mp4"
            clip.write_bytes(b"fake-video")
            shot = {
                "index": 1, "duration": 3.0, "source": str(clip),
                "in_point": 0.0, "speed": 1.0, "motion": "pan_right",
                "punch_in": 1.0, "fill": editor.FIT_MODE,
            }
            editor.render_footage_shot(
                shot, str(Path(tmp) / "out.mp4"), run_command=capture,
            )
        self.assertEqual(len(commands), 1)
        self.assertNotIn("gblur", commands[0])
        self.assertIn("min(1,n/", commands[0])


class StillCoverTests(unittest.TestCase):
    """(ii) Every still renders full-bleed cover — no fit, no blur."""

    def _still_edit(self, width, height):
        return _plan(
            [{"media_file": "still.jpg", "visual_type": "reference_image",
              "narration": "one"}],
            [(0.0, 6.0, 6.0)],
            probe=_probe(width=width, height=height),
        )

    def test_portrait_still_gets_the_cover_crop(self):
        edit = self._still_edit(900, 1600)
        shot = edit["shots"][0]
        self.assertEqual(shot["fill"], editor.COVER_MODE)
        graph = editor.footage_shot_filter(shot, width=1080, height=1920, fps=30)
        self.assertNotIn("gblur", graph)

    def test_square_still_gets_the_cover_crop(self):
        edit = self._still_edit(1000, 1000)
        self.assertEqual(edit["shots"][0]["fill"], editor.COVER_MODE)

    def test_unknown_dimension_still_gets_the_cover_crop(self):
        edit = self._still_edit(0, 0)
        self.assertEqual(edit["shots"][0]["fill"], editor.COVER_MODE)

    def test_render_still_shot_without_a_planned_fill_is_cover(self):
        commands = []

        def capture(command):
            commands.append(" ".join(str(part) for part in command))

        with tempfile.TemporaryDirectory() as tmp:
            still = Path(tmp) / "still.jpg"
            still.write_bytes(b"fake-image")
            shot = {"index": 1, "duration": 3.0, "source": str(still),
                    "motion": "push_in", "punch_in": 1.0}
            editor.render_still_shot(
                shot, str(Path(tmp) / "out.mp4"), run_command=capture,
            )
        self.assertEqual(len(commands), 1)
        self.assertNotIn("gblur", commands[0])


class NoBlurRegressionTests(unittest.TestCase):
    """(iii) A mixed film produces no blurred fill anywhere."""

    def test_no_shot_graph_in_a_mixed_film_contains_gblur(self):
        scenes = [
            {"media_file": "wide.mp4", "narration": "landscape footage"},
            {"media_file": "whole.mp4", "narration": "whole frame",
             "smart_vertical_reframe": dict(WHOLE_FRAME)},
            {"media_file": "tall.jpg", "visual_type": "reference_image",
             "narration": "portrait still"},
            {"media_file": "flat.jpg", "visual_type": "reference_image",
             "narration": "landscape still"},
        ]
        probes = {
            "wide.mp4": _probe(width=1920, height=1080),
            "whole.mp4": _probe(width=1920, height=1080),
            "tall.jpg": _probe(width=900, height=1600),
            "flat.jpg": _probe(width=1920, height=1080),
        }
        edit = editor.plan_shots(
            {"scenes": scenes},
            [(0.0, 6.0, 6.0), (6.0, 12.0, 6.0),
             (12.0, 18.0, 6.0), (18.0, 24.0, 6.0)],
            probe=lambda path: probes[str(path)](path),
            fps=30, width=1080, height=1920,
        )
        self.assertGreater(edit["summary"]["fit_fill_shots"], 0)
        self.assertGreater(edit["summary"]["cover_fill_shots"], 0)
        for shot in edit["shots"]:
            graph = editor.footage_shot_filter(
                shot, width=1080, height=1920, fps=30
            )
            self.assertNotIn("gblur", graph, f"shot {shot['index']}")
            self.assertNotIn("overlay", graph, f"shot {shot['index']}")


if __name__ == "__main__":
    unittest.main()
