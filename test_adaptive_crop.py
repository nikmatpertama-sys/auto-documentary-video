import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import main


class MM5AdaptiveDownloadTests(unittest.TestCase):
    def test_default_download_budget_remains_180_mb(self):
        self.assertEqual(main.candidate_download_limit(0.60, {}), 180 * 1024 * 1024)

    def test_relevant_landscape_can_use_650_mb_budget(self):
        self.assertEqual(main.candidate_download_limit(0.76, {}), 650 * 1024 * 1024)

    def test_exceptionally_relevant_candidate_can_use_900_mb_budget(self):
        self.assertEqual(main.candidate_download_limit(0.91, {}), 900 * 1024 * 1024)

    def test_known_file_size_above_relevance_budget_is_rejected_before_download(self):
        with self.assertRaisesRegex(RuntimeError, "above its relevance-based"):
            main.candidate_download_limit(0.76, {"file_size": 700 * 1024 * 1024})

    def test_known_550_mb_file_is_allowed_for_high_relevance_candidate(self):
        limit = main.candidate_download_limit(0.80, {"file_size": 550 * 1024 * 1024})
        self.assertGreaterEqual(limit, 550 * 1024 * 1024)

    def test_downloader_streams_file_larger_than_small_custom_limit(self):
        payload = b"x" * 60000

        class FakeResponse:
            status_code = 200
            headers = {"Content-Length": str(len(payload))}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, _chunk_size):
                yield payload[:30000]
                yield payload[30000:]

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "clip.mp4"
            with patch.object(main, "_footage_source_get", return_value=FakeResponse()):
                main.download_stream(
                    "https://example.test/clip.mp4", target,
                    source="Internet Archive", max_bytes=100000,
                )
            self.assertEqual(target.stat().st_size, 60000)
            self.assertFalse(target.with_name(target.name + ".part").exists())

    def test_downloader_resumes_partial_file_using_http_range(self):
        payload = b"a" * 1000 + b"b" * 59000

        class FakeResponse:
            status_code = 206
            headers = {
                "Content-Length": "59000",
                "Content-Range": "bytes 1000-59999/60000",
            }

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, _chunk_size):
                yield payload[1000:]

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "clip.mp4"
            part = target.with_name(target.name + ".part")
            part.write_bytes(payload[:1000])
            with patch.object(main, "_footage_source_get", return_value=FakeResponse()) as get:
                main.download_stream(
                    "https://example.test/clip.mp4", target,
                    source="NASA", max_bytes=100000,
                )
            self.assertEqual(target.read_bytes(), payload)
            headers = get.call_args.kwargs["headers"]
            self.assertEqual(headers["Range"], "bytes=1000-")

    def test_download_limit_removes_oversized_partial_file(self):
        payload = b"x" * 60000

        class FakeResponse:
            status_code = 200
            headers = {"Content-Length": str(len(payload))}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, _chunk_size):
                yield payload

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "clip.mp4"
            with patch.object(main, "_footage_source_get", return_value=FakeResponse()):
                with self.assertRaisesRegex(RuntimeError, "above the"):
                    main.download_stream(
                        "https://example.test/clip.mp4", target,
                        source="NASA", max_bytes=55000,
                    )
            self.assertFalse(target.exists())
            self.assertFalse(target.with_name(target.name + ".part").exists())


class MM5SmartCropGeometryTests(unittest.TestCase):
    def setUp(self):
        self.source_info = {
            "width": 1920,
            "height": 1080,
            "aspect_ratio": 16 / 9,
            "rotation_degrees": 0,
        }
        self.frame_times = [1.0, 2.5, 4.0, 5.5, 7.0, 8.5]
        centers = [0.34, 0.36, 0.39, 0.42, 0.46, 0.49]
        self.payload = {
            "subject": "tiger walking through the forest",
            "subject_visible": True,
            "composition_fits": True,
            "reason": "The tiger remains fully inside a moving portrait window.",
            "frames": [
                {
                    "bbox": [center - 0.055, 0.18, center + 0.055, 0.82],
                    "confidence": 0.92,
                }
                for center in centers
            ],
        }

    def test_16_9_landscape_is_eligible_for_smart_reframe(self):
        self.assertTrue(main.is_smart_reframe_eligible(1920, 1080, 16 / 9))

    def test_native_portrait_is_not_sent_through_landscape_reframe(self):
        self.assertFalse(main.is_smart_reframe_eligible(1080, 1920, 9 / 16))
        self.assertTrue(main.is_native_portrait_916(1080, 1920))

    def test_square_and_4_5_sources_are_not_accepted_as_landscape_crop(self):
        self.assertFalse(main.is_smart_reframe_eligible(1080, 1080, 1.0))
        self.assertFalse(main.is_smart_reframe_eligible(1080, 1350, 0.8))

    def test_low_resolution_landscape_is_rejected(self):
        self.assertFalse(main.is_smart_reframe_eligible(1280, 600, 1280 / 600))

    def test_valid_boxes_produce_smooth_dynamic_crop_plan(self):
        plan = main.validate_smart_crop_plan(self.payload, self.source_info, self.frame_times)
        self.assertEqual(plan["mode"], "ai_content_aware_dynamic_crop")
        self.assertEqual(len(plan["points"]), 6)
        self.assertTrue(all(0 <= point["x"] <= 1 - plan["crop_width_fraction"] for point in plan["points"]))
        self.assertGreater(plan["points"][-1]["x"], plan["points"][0]["x"])

    def test_content_too_wide_for_9_16_keeps_the_whole_frame(self):
        # A subject wider than a 9:16 window must never be cut off. The framing
        # keeps every pixel instead: full frame over a blurred copy of itself.
        payload = json.loads(json.dumps(self.payload))
        payload["frames"][2]["bbox"] = [0.15, 0.1, 0.75, 0.9]
        plan = main.validate_smart_crop_plan(payload, self.source_info, self.frame_times)
        self.assertEqual(plan["mode"], main.WHOLE_FRAME_FIT_MODE)
        self.assertIn("whole frame is shown", plan["reason"])
        self.assertEqual(plan["source_width"], 1920)
        self.assertEqual(plan["source_height"], 1080)

    def test_ai_must_explicitly_confirm_subject_and_composition(self):
        payload = json.loads(json.dumps(self.payload))
        payload["composition_fits"] = False
        with self.assertRaisesRegex(RuntimeError, "cannot be kept"):
            main.validate_smart_crop_plan(payload, self.source_info, self.frame_times)

    def test_low_confidence_or_invalid_boxes_are_rejected(self):
        payload = json.loads(json.dumps(self.payload))
        payload["frames"][0]["confidence"] = 0.20
        with self.assertRaisesRegex(RuntimeError, "confidence is too low"):
            main.validate_smart_crop_plan(payload, self.source_info, self.frame_times)

        payload = json.loads(json.dumps(self.payload))
        payload["frames"][0]["bbox"] = [-0.1, 0.1, 0.2, 0.8]
        with self.assertRaisesRegex(RuntimeError, "out-of-range"):
            main.validate_smart_crop_plan(payload, self.source_info, self.frame_times)

    def test_missing_box_for_any_sampled_frame_is_rejected(self):
        payload = json.loads(json.dumps(self.payload))
        payload["frames"].pop()
        with self.assertRaisesRegex(RuntimeError, "one bounding box for every"):
            main.validate_smart_crop_plan(payload, self.source_info, self.frame_times)

    def test_crop_window_keeps_safe_even_dimensions_and_dynamic_expression(self):
        plan = main.validate_smart_crop_plan(self.payload, self.source_info, self.frame_times)
        plan["source_duration"] = 10.0
        crop_width, crop_height, expression = main.smart_crop_geometry(self.source_info, plan)
        self.assertEqual(crop_width % 2, 0)
        self.assertEqual(crop_height % 2, 0)
        self.assertEqual(crop_height, 1080)
        self.assertAlmostEqual(crop_width / crop_height, 9 / 16, delta=0.002)
        self.assertIn("mod(t,10.0000)", expression)
        self.assertIn("if(lt(mod(t", expression)

    def test_interpolated_crop_position_moves_between_tracking_points(self):
        plan = main.validate_smart_crop_plan(self.payload, self.source_info, self.frame_times)
        at_start = main.crop_x_at_time(plan, 1.0)
        at_middle = main.crop_x_at_time(plan, 4.75)
        at_end = main.crop_x_at_time(plan, 8.5)
        self.assertLess(at_start, at_middle)
        self.assertLess(at_middle, at_end)

    def test_dynamic_crop_filter_has_9_16_crop_and_scaling(self):
        plan = main.validate_smart_crop_plan(self.payload, self.source_info, self.frame_times)
        plan["source_duration"] = 10.0
        crop_filter = main.smart_crop_filter(self.source_info, plan)
        self.assertIn("crop=608:1080", crop_filter)
        self.assertIn("scale=768:-2", crop_filter)

    def test_wrong_source_dimensions_in_crop_plan_are_rejected(self):
        plan = main.validate_smart_crop_plan(self.payload, self.source_info, self.frame_times)
        plan["source_duration"] = 10.0
        wrong_info = dict(self.source_info, width=1280)
        with self.assertRaisesRegex(RuntimeError, "do not match"):
            main.smart_crop_geometry(wrong_info, plan)

    def test_ai_json_parser_accepts_crop_plan_schema_without_visual_verdict_fields(self):
        raw = json.dumps(self.payload)
        parsed = main._parse_visual_json("Test vision", raw)
        self.assertTrue(parsed["composition_fits"])
        self.assertEqual(len(parsed["frames"]), 6)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools are required")
class MM5FFmpegReframeTests(unittest.TestCase):
    def test_dynamic_landscape_crop_renders_native_9_16_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.mp4"
            output = root / "vertical.mp4"
            create = __import__("subprocess").run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=12",
                    "-t", "2", "-pix_fmt", "yuv420p", str(source),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(create.returncode, 0, create.stderr)
            info = main.ffprobe_video_info(source)
            payload = {
                "subject": "moving test chart",
                "subject_visible": True,
                "composition_fits": True,
                "reason": "synthetic unit-test content",
                "frames": [
                    {"bbox": [0.32 + index * 0.015, 0.1, 0.42 + index * 0.015, 0.9], "confidence": 0.95}
                    for index in range(6)
                ],
            }
            frame_times = [0.2, 0.45, 0.7, 0.95, 1.2, 1.5]
            plan = main.validate_smart_crop_plan(payload, info, frame_times)
            plan["source_duration"] = main.ffprobe_duration(source)
            main.render_footage_scene(source, 1.5, output, smart_crop_plan=plan)
            output_info = main.ffprobe_video_info(output)
            self.assertTrue(main.is_native_portrait_916(
                output_info["width"], output_info["height"],
                aspect_ratio=output_info["aspect_ratio"],
            ))

    def test_whole_frame_fit_renders_native_9_16_without_cropping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.mp4"
            output = root / "vertical.mp4"
            create = __import__("subprocess").run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=12",
                    "-t", "2", "-pix_fmt", "yuv420p", str(source),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(create.returncode, 0, create.stderr)
            info = main.ffprobe_video_info(source)
            plan = main.whole_frame_fit_plan(info, "wide test chart", "subject is too wide")
            main.render_footage_scene(source, 1.5, output, smart_crop_plan=plan)
            output_info = main.ffprobe_video_info(output)
            self.assertEqual((output_info["width"], output_info["height"]), (main.W, main.H))
            self.assertAlmostEqual(main.ffprobe_duration(output), 1.5, delta=0.2)

    def test_landscape_render_without_crop_plan_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.mp4"
            output = root / "vertical.mp4"
            create = __import__("subprocess").run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10",
                    "-t", "1", "-pix_fmt", "yuv420p", str(source),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(create.returncode, 0, create.stderr)
            with self.assertRaisesRegex(RuntimeError, "without a verified AI smart-crop plan"):
                main.render_footage_scene(source, 1.0, output)


class MM5SelectionIntegrationTests(unittest.TestCase):
    def _run_landscape_candidate(self, crop_verdict=True):
        from unittest.mock import patch
        scene = {
            "visual_query": "tiger walking in rainforest",
            "visual_queries": [],
            "narration": "A tiger moves quietly through its forest habitat.",
        }
        hit = {
            "source": "Internet Archive",
            "id": "landscape-tiger-test",
            "url": "https://example.test/tiger.mp4",
            "page_url": "https://archive.org/details/landscape-tiger-test",
            "title": "Tiger walking in rainforest documentary footage",
            "tags": "tiger walking rainforest wildlife forest habitat",
            "metadata": "Tiger walking in a natural rainforest habitat",
            "creator": "Test Creator",
            "license": "CC0",
            "width": 1920,
            "height": 1080,
            "duration": 12,
        }
        crop_plan = {
            "mode": "ai_content_aware_dynamic_crop",
            "target_aspect": "9:16",
            "source_width": 1920,
            "source_height": 1080,
            "source_aspect_ratio": 16 / 9,
            "crop_width_fraction": 9 / 16 / (16 / 9),
            "source_duration": 12,
            "subject": "tiger",
            "reason": "The tiger fits in a moving portrait window.",
            "vision_provider": "TestVision",
            "points": [
                {"t": t, "x": 0.20 + index * 0.012, "bbox": [0.25, 0.1, 0.37, 0.9], "confidence": 0.95}
                for index, t in enumerate([1.2, 2.7, 4.2, 5.7, 7.2, 8.7])
            ],
        }
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            try:
                os.chdir(root)
                verification_results = [
                    (True, 0.95, "Original frames show the requested tiger.", "TestVision"),
                    (crop_verdict, 0.91 if crop_verdict else 0.31,
                     "Cropped frames retain the tiger." if crop_verdict else "The tiger leaves the crop.",
                     "TestVision"),
                ]
                def fake_download(_url, dest, source=None, max_bytes=None):
                    Path(dest).parent.mkdir(parents=True, exist_ok=True)
                    Path(dest).write_bytes(b"x" * 60000)

                with patch.multiple(
                    main,
                    OUT=root / "output",
                    FOOT=root / "output" / "footage",
                    CACHE=root / ".api-cache",
                    # This test pins the pre-Tahap 4 fail-closed contract: without
                    # generated visuals a rejected candidate ends the run.
                    ENABLE_CODE_VISUALS=False,
                    GROQ_KEYS=["unit-test-key"],
                    OPENROUTER_KEYS=[],
                    GEMINI_KEYS=[],
                    CLOUDFLARE_CREDENTIALS=[],
                ), \
                     patch.object(main, "search_all_footage_sources", return_value=[dict(hit)]), \
                     patch.object(main, "expand_visual_queries", return_value=["tiger walking rainforest"]), \
                     patch.object(main, "candidate_matches_visual_anchors", return_value=True), \
                     patch.object(main, "unrequested_context_conflicts", return_value=()), \
                     patch.object(main, "relevance_score", return_value=(0.80, 3, 3)), \
                     patch.object(main, "download_stream", side_effect=fake_download), \
                     patch.object(main, "ffprobe_video_info", return_value={
                         "width": 1920, "height": 1080, "aspect_ratio": 16 / 9,
                         "sample_aspect_ratio": "1:1", "rotation_degrees": 0,
                     }), \
                     patch.object(main, "verify_footage_visually", side_effect=verification_results), \
                     patch.object(main, "analyze_smart_crop", return_value=dict(crop_plan)), \
                     patch.object(main, "extract_smart_crop_verification_frames", return_value=[b"a", b"b", b"c"]), \
                     patch.object(main, "visual_query_rescue", return_value=[]):
                    result_plan = {"scenes": [scene]}
                    if crop_verdict:
                        main.fetch_footage(result_plan)
                        self.assertEqual(scene["smart_vertical_reframe"]["mode"], "ai_content_aware_dynamic_crop")
                        self.assertEqual(scene["output_aspect_ratio"], "9:16")
                        return True
                    with self.assertRaisesRegex(RuntimeError, "could not obtain verified relevant footage"):
                        main.fetch_footage(result_plan)
                    return False
            finally:
                os.chdir(original_cwd)

    def test_landscape_candidate_is_selected_only_after_post_crop_verification(self):
        self.assertTrue(self._run_landscape_candidate(crop_verdict=True))

    def test_landscape_candidate_is_rejected_when_post_crop_verification_fails(self):
        self.assertFalse(self._run_landscape_candidate(crop_verdict=False))


class MM5VisionPayloadTests(unittest.TestCase):
    def test_gemini_crop_tracker_receives_all_six_timestamped_frames(self):
        class FakeResponse:
            status_code = 200
            text = ""
            def json(self):
                return {"candidates": [{"content": {"parts": [{"text": json.dumps({"subject_visible": True})}]}}]}

        captured = {}
        def fake_post(url, **kwargs):
            captured.update(kwargs)
            return FakeResponse()

        with patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
             patch.object(main, "_observe_provider_response", return_value=None), \
             patch.object(main, "VISION_MODEL", "test-vision-model"):
            result = main._verify_with_gemini(
                [b"frame1", b"frame2", b"frame3", b"frame4", b"frame5", b"frame6"],
                "Return crop boxes.", api_key="test-key", return_json=True,
            )
        self.assertTrue(result["subject_visible"])
        parts = captured["json"]["contents"][0]["parts"]
        self.assertEqual(len(parts), 7)  # one instruction + six sampled frames



SOURCE_16_9 = {
    "width": 1920,
    "height": 1080,
    "aspect_ratio": 16 / 9,
    "sample_aspect_ratio": "1:1",
    "rotation_degrees": 0,
}
CROP_FRAME_TIMES = [1.2, 2.7, 4.2, 5.7, 7.2, 8.7]


def _sampled_frames(times=CROP_FRAME_TIMES):
    return [{"t": timestamp, "image": b"frame"} for timestamp in times]


class MM7CropBatchingTests(unittest.TestCase):
    """Six sampled frames must never be sent as one oversized request."""

    def _analyze(self, shift_second_batch=False):
        calls = []

        def fake_vision(provider, api_key, model, frames, prompt, return_json=False):
            calls.append(len(frames))
            offset = sum(calls[:-1])
            shift = 0.35 if (shift_second_batch and offset >= 3) else 0.0
            boxes = [
                {
                    "bbox": [
                        0.40 + shift + 0.006 * (offset + index),
                        0.15,
                        0.52 + shift + 0.006 * (offset + index),
                        0.85,
                    ],
                    "confidence": 0.92,
                }
                for index in range(len(frames))
            ]
            return {
                "subject": "tiger",
                "subject_kind": "discrete",
                "subject_visible": True,
                "composition_fits": True,
                "reason": "The tiger is visible in every sampled frame.",
                "frames": boxes,
            }

        with patch.object(main, "GROQ_KEYS", ["groq-test-key"]), \
             patch.object(main, "OPENROUTER_KEYS", []), \
             patch.object(main, "GEMINI_KEYS", []), \
             patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             patch.object(main, "QUOTA_ROUTER", __import__("quota_router").QuotaAwareRouter()), \
             patch.object(main, "extract_crop_analysis_frames", return_value=_sampled_frames()), \
             patch.object(main, "ffprobe_duration", return_value=12.0), \
             patch.object(main, "_verify_with_openai_compatible_vision", side_effect=fake_vision):
            plan = main.analyze_smart_crop(
                "clip.mp4",
                {"visual_query": "tiger walking", "narration": "A tiger walks."},
                "tiger walking",
                "TITLE: tiger",
                dict(SOURCE_16_9),
            )
        return plan, calls

    def test_groq_crop_requests_never_exceed_three_images(self):
        plan, calls = self._analyze()
        self.assertEqual(calls, [3, 3])
        self.assertEqual(plan["frame_batching"]["requests"], 2)
        self.assertEqual(plan["frame_batching"]["sampled_frames"], 6)
        self.assertLessEqual(max(calls), main.vision_image_limit("Groq"))

    def test_batched_answers_merge_in_original_frame_order(self):
        plan, _calls = self._analyze()
        self.assertEqual(plan["mode"], main.DYNAMIC_CROP_MODE)
        self.assertEqual(plan["frame_selection"], "batched_multi_request")
        self.assertEqual(len(plan["points"]), 6)
        self.assertEqual(
            [round(point["t"], 3) for point in plan["points"]], CROP_FRAME_TIMES
        )
        boxes = [point["bbox"] for point in plan["points"]]
        self.assertEqual(boxes[0], [0.4, 0.15, 0.52, 0.85])
        self.assertAlmostEqual(boxes[-1][0], 0.4 + 0.006 * 5, places=5)

    def test_inconsistent_merged_track_uses_a_representative_frame(self):
        plan, calls = self._analyze(shift_second_batch=True)
        self.assertEqual(calls, [3, 3])
        self.assertEqual(plan["frame_selection"], "representative_frame")
        self.assertEqual(len(plan["points"]), 2)
        self.assertIn("Representative-frame tracking", plan["reason"])

    def test_seven_verified_candidates_each_plan_without_an_oversized_request(self):
        # The production log had seven candidates pass visual verification and
        # then fail on the crop request. Each of them must now plan in two
        # compliant requests, and every plan must be usable.
        for _candidate in range(7):
            plan, calls = self._analyze()
            self.assertEqual(calls, [3, 3])
            self.assertEqual(plan["mode"], main.DYNAMIC_CROP_MODE)
            self.assertEqual(len(plan["points"]), 6)

    def test_payload_guard_refuses_six_images_for_groq(self):
        with patch.object(main, "post_with_transient_retry") as post:
            with self.assertRaises(main.VisionPayloadError):
                main._verify_with_openai_compatible_vision(
                    "Groq", "key", "model", [b"f"] * 6, "prompt", return_json=True
                )
            post.assert_not_called()

    def test_crop_payload_error_moves_to_the_next_provider_without_retiring_it(self):
        from quota_router import QuotaAwareRouter

        groq_calls = []

        def dispatch(provider, api_key, model, frames, prompt, return_json=False):
            if provider == "Groq":
                groq_calls.append(len(frames))
                raise main.VisionProviderError(
                    "Groq", 400, "maximum of 3 images per request"
                )
            offset = sum(calls_seen)
            calls_seen.append(len(frames))
            return {
                "subject": "tiger",
                "subject_kind": "discrete",
                "subject_visible": True,
                "composition_fits": True,
                "reason": "tiger visible",
                "frames": [
                    {
                        "bbox": [0.40 + 0.006 * (offset + index), 0.15,
                                 0.52 + 0.006 * (offset + index), 0.85],
                        "confidence": 0.9,
                    }
                    for index in range(len(frames))
                ],
            }

        calls_seen = []
        disabled = set()
        router = QuotaAwareRouter()
        # The OpenRouter preflight talks to the real key endpoint; this unit test
        # must not depend on the network.
        router._probe_openrouter = lambda route: None
        with patch.object(main, "GROQ_KEYS", ["groq-key"]), \
             patch.object(main, "OPENROUTER_KEYS", ["openrouter-key"]), \
             patch.object(main, "GEMINI_KEYS", []), \
             patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             patch.object(main, "QUOTA_ROUTER", router), \
             patch.object(main, "VISION_DISABLED_PROVIDERS", disabled), \
             patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}), \
             patch.object(main, "extract_crop_analysis_frames", return_value=_sampled_frames()), \
             patch.object(main, "ffprobe_duration", return_value=12.0), \
             patch.object(main, "_verify_with_openai_compatible_vision", side_effect=dispatch):
            plan = main.analyze_smart_crop(
                "clip.mp4",
                {"visual_query": "tiger walking", "narration": "A tiger walks."},
                "tiger walking",
                "TITLE: tiger",
                dict(SOURCE_16_9),
            )
        self.assertEqual(groq_calls, [3])
        self.assertEqual(plan["mode"], main.DYNAMIC_CROP_MODE)
        self.assertIn("OpenRouter", plan["vision_provider"])
        self.assertEqual(len(calls_seen), 2)
        self.assertFalse(any(route.startswith("GroqCrop") for route in disabled))

    def test_gemini_still_receives_all_six_frames(self):
        class FakeResponse:
            status_code = 200
            text = ""

            def json(self):
                return {
                    "candidates": [
                        {"content": {"parts": [{"text": json.dumps({"ok": True})}]}}
                    ]
                }

        captured = {}

        def fake_post(url, **kwargs):
            captured.update(kwargs)
            return FakeResponse()

        with patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
             patch.object(main, "_observe_provider_response", return_value=None):
            main._verify_with_gemini(
                [b"f1", b"f2", b"f3", b"f4", b"f5", b"f6"],
                "prompt",
                api_key="key",
                return_json=True,
            )
        parts = captured["json"]["contents"][0]["parts"]
        self.assertEqual(len(parts), 7)


class MM7FramingStatusTests(unittest.TestCase):
    """A crop failure must never erase an existing visual PASS."""

    def _run(self, crop_effect, verification_results):
        from quota_router import QuotaAwareRouter

        scene = {
            "visual_query": "tiger walking in rainforest",
            "visual_queries": [],
            "narration": "A tiger moves quietly through its forest habitat.",
        }
        hit = {
            "source": "Internet Archive",
            "id": "landscape-tiger-status",
            "url": "https://example.test/tiger.mp4",
            "page_url": "https://archive.org/details/landscape-tiger-status",
            "title": "Tiger walking in rainforest documentary footage",
            "tags": "tiger walking rainforest wildlife forest habitat",
            "metadata": "Tiger walking in a natural rainforest habitat",
            "creator": "Test Creator",
            "license": "CC0",
            "width": 1920,
            "height": 1080,
            "duration": 12,
        }

        def fake_download(_url, dest, source=None, max_bytes=None):
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"x" * 60000)

        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            try:
                os.chdir(root)
                with patch.multiple(
                    main,
                    OUT=root / "output",
                    FOOT=root / "output" / "footage",
                    CACHE=root / ".api-cache",
                    QUOTA_ROUTER=QuotaAwareRouter(),
                    VISION_DISABLED_PROVIDERS=set(),
                    VISION_PROVIDER_COOLDOWN_UNTIL={},
                    GROQ_KEYS=["unit-test-key"],
                    OPENROUTER_KEYS=[],
                    GEMINI_KEYS=[],
                    CLOUDFLARE_CREDENTIALS=[],
                ), \
                     patch.object(main, "search_all_footage_sources", return_value=[dict(hit)]), \
                     patch.object(main, "expand_visual_queries", return_value=["tiger walking rainforest"]), \
                     patch.object(main, "candidate_matches_visual_anchors", return_value=True), \
                     patch.object(main, "unrequested_context_conflicts", return_value=()), \
                     patch.object(main, "relevance_score", return_value=(0.80, 3, 3)), \
                     patch.object(main, "download_stream", side_effect=fake_download), \
                     patch.object(main, "ffprobe_video_info", return_value=dict(SOURCE_16_9)), \
                     patch.object(main, "verify_footage_visually", side_effect=verification_results), \
                     patch.object(main, "analyze_smart_crop", side_effect=crop_effect), \
                     patch.object(main, "extract_smart_crop_verification_frames", return_value=[b"a", b"b", b"c"]), \
                     patch.object(main, "visual_query_rescue", return_value=[]):
                    main.fetch_footage({"scenes": [scene]})
                return scene
            finally:
                os.chdir(original_cwd)

    def test_crop_api_failure_keeps_the_visual_pass_and_frames_the_whole_shot(self):
        scene = self._run(
            main.CropProviderUnavailable("Groq crop tracker HTTP 400: bad request"),
            [(True, 0.95, "Original frames show the requested tiger.", "TestVision")],
        )
        self.assertEqual(scene["visual_verification"]["status"], "approved")
        self.assertEqual(scene["visual_status"], main.ASSET_VISUAL_VERIFIED)
        self.assertEqual(scene["crop_status"], main.ASSET_REFRAME_READY)
        self.assertEqual(scene["crop_failure"]["status"], main.ASSET_CROP_FAILED_API)
        self.assertEqual(scene["asset_status"], main.ASSET_APPROVED)
        self.assertEqual(
            scene["smart_vertical_reframe"]["mode"], main.WHOLE_FRAME_FIT_MODE
        )

    def test_invalid_crop_trajectory_falls_back_to_the_whole_frame(self):
        scene = self._run(
            main.CropPlanInvalid("subject moves too abruptly for a smooth crop"),
            [(True, 0.93, "Original frames show the requested tiger.", "TestVision")],
        )
        self.assertEqual(scene["crop_failure"]["status"], main.ASSET_CROP_INVALID)
        self.assertEqual(scene["visual_status"], main.ASSET_VISUAL_VERIFIED)
        self.assertEqual(
            scene["smart_vertical_reframe"]["mode"], main.WHOLE_FRAME_FIT_MODE
        )
        self.assertEqual(scene["smart_vertical_reframe"]["framing_fallback_from"],
                         main.ASSET_CROP_INVALID)

    def test_planner_composition_rejection_is_a_visual_rejection(self):
        with patch.object(main, "ENABLE_CODE_VISUALS", False):
            with self.assertRaisesRegex(RuntimeError, "could not obtain verified relevant footage"):
                self._run(
                    main.CropCompositionRejected(
                        "Required scene content cannot be kept inside one vertical crop"
                    ),
                    [(True, 0.94, "Original frames show the requested tiger.", "TestVision")],
                )


if __name__ == "__main__":
    unittest.main()
