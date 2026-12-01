"""Tests for the capacity fixes: DeepSeek routing and repair length grace.

Two production runs aborted with "All configured AI providers failed" while a
DEEPSEEK_API_KEY secret sat unused, and a fact-check repair was thrown away
because the corrected script was shorter than the length gate. Both are pinned
here.
"""

import contextlib
import unittest
from unittest import mock

import main


def _plan(scenes=6):
    narration = (
        "Ants live in soil and build nests under stones where the queen lays "
        "her eggs and workers feed the brood every day."
    )
    scene_list = []
    for index in range(scenes):
        scene_list.append({
            "narration": narration,
            "visual_query": "ant colony close",
            "visual_queries": ["ant colony"],
            "source_label": "Ant",
            "source_url": "https://en.wikipedia.org/wiki/Ant",
        })
    script = " ".join(scene["narration"] for scene in scene_list)
    return {"title": "Ants", "hook": "What if a colony thinks?", "script": script, "scenes": scene_list}


class DeepSeekRoutingTests(unittest.TestCase):
    def test_deepseek_uses_its_own_endpoint_and_model(self):
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured["url"] = url
            captured["payload"] = json
            response = mock.Mock(status_code=200, text="")
            response.json.return_value = {
                "choices": [{"message": {"content": '{"ok": true}'}}],
            }
            return response

        with mock.patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
                mock.patch.object(main, "_observe_provider_response"):
            result = main.call_openai_compatible("DeepSeek", "key", "deepseek-chat", "prompt")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(captured["url"], "https://api.deepseek.com/chat/completions")
        self.assertEqual(captured["payload"]["model"], "deepseek-chat")
        self.assertEqual(captured["payload"]["max_tokens"], 6000)

    def test_deepseek_is_a_plan_route_when_configured(self):
        with mock.patch.object(main, "GROQ_KEYS", []), \
                mock.patch.object(main, "OPENROUTER_KEYS", []), \
                mock.patch.object(main, "GEMINI_KEYS", []), \
                mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
                mock.patch.object(main, "DEEPSEEK_KEYS", ["deepseek-key"]):
            plan = _plan()
            with mock.patch.object(main, "call_openai_compatible", return_value=plan) as caller:
                result = main.gemini_plan("Ant colony life cycle", research_brief="Ants live in colonies.")
        self.assertEqual(result["title"], "Ants")
        self.assertEqual(caller.call_args[0][0], "DeepSeek")


class PlanLengthGraceTests(unittest.TestCase):
    def test_short_draft_is_accepted_so_the_duration_expansion_can_extend_it(self):
        draft = _plan(scenes=4)
        self.assertLess(len(draft["script"].split()), 120)
        import os
        import tempfile

        original = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            os.chdir(temp_dir)
            try:
                with mock.patch.object(main, "GROQ_KEYS", []), \
                        mock.patch.object(main, "OPENROUTER_KEYS", []), \
                        mock.patch.object(main, "GEMINI_KEYS", []), \
                        mock.patch.object(main, "DEEPSEEK_KEYS", []), \
                        mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", [{"token": "t", "account_id": "a"}]), \
                        mock.patch.object(main, "call_cloudflare_chat", return_value=draft):
                    result = main.gemini_plan("Ant colony life cycle", research_brief="Ants live in colonies.")
                written = os.path.isfile(os.path.join(temp_dir, "plan.json"))
            finally:
                os.chdir(original)
        self.assertEqual(len(result["scenes"]), 4)
        self.assertTrue(written)


class DurationExtensionTests(unittest.TestCase):
    def test_extension_asks_again_when_the_estimate_is_missed(self):
        short = _plan(scenes=4)
        deeper = dict(short, scenes=[dict(scene) for scene in short["scenes"]])
        deeper_sentences = [
            f"Chamber {index} holds larvae while nurses carry food through the "
            "tunnel and the queen lays more eggs in the warm dark, while guards "
            "patrol the entrance and keep the whole colony safe."
            for index in range(4)
        ]
        for scene, sentence in zip(deeper["scenes"], deeper_sentences):
            scene["narration"] = sentence
        deeper["script"] = " ".join(deeper_sentences)
        with mock.patch.object(main, "call_json_with_providers",
                               side_effect=[(short, "mock"), (deeper, "mock")]) as caller:
            result = main.extend_plan_for_duration(
                dict(short, scenes=[dict(scene) for scene in short["scenes"]]),
                "brief",
                target_words=120,
            )
        self.assertEqual(caller.call_count, 2)
        self.assertIn("Chamber 0", result["script"])

    def test_extension_never_fails_on_length_and_keeps_the_longest_draft(self):
        # MM7.5: no word floor exists, so a provider that keeps answering short
        # must not abort the run; the orchestrator measures the next voice-over.
        short = _plan(scenes=4)
        with mock.patch.object(main, "call_json_with_providers",
                               side_effect=[(short, "mock")] * 3):
            result = main.extend_plan_for_duration(
                dict(short, scenes=[dict(scene) for scene in short["scenes"]]),
                "brief",
                target_words=400,
            )
        self.assertTrue(result["script"])
        self.assertTrue(result["cta"]["text"])

    def test_extension_accepts_a_plan_of_any_length(self):
        short = _plan(scenes=4)
        long_plan = dict(short, scenes=[dict(scene) for scene in short["scenes"]])
        long_sentences = [
            f"Chamber {index} keeps the brood dry while workers carry larvae "
            "between rooms and the queen lays another batch of eggs."
            for index in range(4)
        ]
        for scene, sentence in zip(long_plan["scenes"], long_sentences):
            scene["narration"] = sentence
        long_plan["script"] = " ".join(long_sentences)
        with mock.patch.object(main, "call_json_with_providers",
                               return_value=(long_plan, "mock")):
            result = main.extend_plan_for_duration(
                dict(short, scenes=[dict(scene) for scene in short["scenes"]]),
                "brief",
                target_words=150,
            )
        self.assertIn("Chamber 0", result["script"])
        self.assertTrue(result["cta"]["text"])


class RepairLengthGraceTests(unittest.TestCase):
    def test_short_but_valid_plan_is_accepted(self):
        plan = _plan(scenes=4)
        self.assertLess(len(plan["script"].split()), 120)
        accepted = main.validate_plan_candidate(dict(plan))
        self.assertTrue(accepted["scenes"])
        self.assertTrue(main.script_cta.ends_with_cta(accepted["script"]))



class ProviderCapabilityTests(unittest.TestCase):
    def test_jobs_are_separated_by_provider_capability(self):
        self.assertTrue(main.provider_supports_job("Groq", main.JOB_CROP_PLANNING))
        self.assertTrue(main.provider_supports_job("Gemini", main.JOB_CROP_PLANNING))
        self.assertTrue(
            main.provider_supports_job("OpenRouter", main.JOB_VISUAL_VERIFICATION)
        )
        self.assertFalse(main.provider_supports_job("Cloudflare", main.JOB_CROP_PLANNING))
        self.assertFalse(
            main.provider_supports_job("DeepSeek", main.JOB_VISUAL_VERIFICATION)
        )
        self.assertTrue(main.provider_supports_job("DeepSeek", main.JOB_TEXT_GENERATION))

    def test_each_production_job_has_its_own_attempt_budget(self):
        for job in (
            "research",
            "script_generation",
            "fact_checking",
            main.JOB_VISUAL_VERIFICATION,
            main.JOB_CROP_PLANNING,
        ):
            self.assertGreaterEqual(main.job_route_budget(job), 1)
        self.assertEqual(main.job_route_budget("unknown-job"), 1)

    def test_crop_planning_requires_a_provider_that_can_see_frames(self):
        cloudflare_only = [{"token": "t", "account_id": "a", "label": "cf"}]
        frames = [{"t": 1.0 + index, "image": b"frame"} for index in range(6)]
        with mock.patch.object(main, "GROQ_KEYS", []), \
             mock.patch.object(main, "OPENROUTER_KEYS", []), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", cloudflare_only), \
             mock.patch.object(
                 main, "extract_crop_analysis_frames", return_value=frames
             ):
            with self.assertRaises(main.CropProviderUnavailable) as caught:
                main.analyze_smart_crop(
                    "clip.mp4", {"visual_query": "a"}, "a", "",
                    {"width": 1920, "height": 1080, "aspect_ratio": 16 / 9},
                )
        self.assertIn("No vision provider that can plan a crop", str(caught.exception))

    def test_crop_error_message_never_reveals_the_key(self):
        from quota_router import QuotaAwareRouter

        secret = "gsk_very-secret-token-value"
        frames = [{"t": 1.0 + index, "image": b"frame"} for index in range(6)]
        with mock.patch.object(main, "GROQ_KEYS", [secret]), \
             mock.patch.object(main, "OPENROUTER_KEYS", []), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             mock.patch.object(main, "QUOTA_ROUTER", QuotaAwareRouter()), \
             mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}), \
             mock.patch.object(
                 main, "extract_crop_analysis_frames", return_value=frames
             ), \
             mock.patch.object(
                 main, "_verify_with_openai_compatible_vision",
                 side_effect=main.VisionProviderError(
                     "Groq", 429, f"rate limit reached for key {secret}"
                 ),
             ):
            with self.assertRaises(main.CropProviderUnavailable) as caught:
                main.analyze_smart_crop(
                    "clip.mp4", {"visual_query": "a"}, "a", "",
                    {"width": 1920, "height": 1080, "aspect_ratio": 16 / 9},
                )
        self.assertNotIn(secret, str(caught.exception))
        self.assertIn("[REDACTED]", str(caught.exception))

    def test_a_short_cooldown_does_not_block_the_footage_stage(self):
        from quota_router import QuotaAwareRouter

        class CoolingResponse:
            status_code = 429
            text = "Rate limit reached for tokens per minute"
            headers = {"Retry-After": "20"}

            def json(self):
                return {}

        router = QuotaAwareRouter()
        with mock.patch.object(main, "GROQ_KEYS", ["cooling-key"]), \
             mock.patch.object(main, "OPENROUTER_KEYS", []), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             mock.patch.object(main, "QUOTA_ROUTER", router), \
             mock.patch.object(main, "VISION_DISABLED_PROVIDERS", set()), \
             mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}):
            scope = main._quota_scope("Groq", api_key="cooling-key")
            router.observe_response("Groq", scope, CoolingResponse(), "groq::cooling")
            readiness = main.visual_readiness_preflight("unit test")
        self.assertEqual(readiness["usable_routes"], 0)
        self.assertEqual(readiness["recoverable_routes"], 1)

    def test_readiness_preflight_stops_a_run_with_no_usable_route(self):
        from quota_router import QuotaAwareRouter

        router = QuotaAwareRouter()
        with mock.patch.object(main, "GROQ_KEYS", ["preflight-key"]), \
             mock.patch.object(main, "OPENROUTER_KEYS", []), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             mock.patch.object(main, "QUOTA_ROUTER", router), \
             mock.patch.object(main, "VISION_DISABLED_PROVIDERS", set()), \
             mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}):
            scope = main._quota_scope("Groq", api_key="preflight-key")
            router.mark_error(
                "Groq", scope, main._quota_credential_id("Groq", "preflight-key"),
                429, "daily quota exhausted for requests per day",
            )
            with self.assertRaisesRegex(RuntimeError, "resumable status"):
                main.visual_readiness_preflight("unit test")
            readiness = main.visual_readiness_preflight(
                "unit test", fail_closed=False
            )
        self.assertEqual(readiness["usable_routes"], 0)
        self.assertEqual(readiness["blocked"][0]["provider"], "Groq")


class RateLimitRecoveryTests(unittest.TestCase):
    """A short rate-limit window must not end the stage as an outage.

    One real run died in fact checking because Gemini's daily quota was gone and
    the only remaining route, Groq, answered "try again in 23.1s". Waiting that
    pause out is the difference between a completed video and nothing.
    """

    def _routes(self, router, groq=(), gemini=()):
        return [
            mock.patch.object(main, "GROQ_KEYS", list(groq)),
            mock.patch.object(main, "OPENROUTER_KEYS", []),
            mock.patch.object(main, "GEMINI_KEYS", list(gemini)),
            mock.patch.object(main, "DEEPSEEK_KEYS", []),
            mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []),
            mock.patch.object(main, "QUOTA_ROUTER", router),
        ]

    def test_a_per_minute_limit_is_waited_out_once(self):
        from quota_router import QuotaAwareRouter

        minute_limit = RuntimeError(
            'Groq HTTP 429: {"error":{"message":"Rate limit reached for model '
            '`openai/gpt-oss-120b` in organization `org_x` on tokens per minute '
            '(TPM): Limit 8000, Used 3723, Requested 7358. Please try again in '
            '23.1075s."}}'
        )
        replies = [minute_limit, {"ok": True}]
        sleeps = []
        with contextlib.ExitStack() as stack:
            for patcher in self._routes(QuotaAwareRouter(), groq=["groq-key"]):
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(
                main, "call_openai_compatible", side_effect=replies
            ))
            stack.enter_context(mock.patch.object(
                main.time, "sleep", side_effect=sleeps.append
            ))
            result, provider = main.call_json_with_providers("prompt", "unit test")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(provider, "Groq key 1")
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 24.1075, places=3)

    def test_a_daily_quota_ends_the_stage_without_waiting(self):
        from quota_router import QuotaAwareRouter

        daily = RuntimeError(
            'Gemini HTTP 429: {"error":{"code":429,"message":"You exceeded your '
            'current quota ... Quota exceeded for metric: generativelanguage.'
            'googleapis.com/generate_content_free_tier_requests, limit: 20, model: '
            'gemini-3.8-flash, description: Generate content requests per day limit '
            'exceeded on Free Tier. Please retry in 22h37m2.274564091s.",'
            '"status":"RESOURCE_EXHAUSTED"}}'
        )
        sleeps = []
        with contextlib.ExitStack() as stack:
            for patcher in self._routes(QuotaAwareRouter(), gemini=["gemini-key"]):
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(
                main, "call_gemini", side_effect=daily
            ))
            stack.enter_context(mock.patch.object(
                main.time, "sleep", side_effect=sleeps.append
            ))
            with self.assertRaisesRegex(RuntimeError, "All configured AI providers"):
                main.call_json_with_providers("prompt", "unit test")
        self.assertEqual(sleeps, [])

    def test_a_route_inside_a_cooldown_is_waited_for(self):
        from quota_router import QuotaAwareRouter

        router = QuotaAwareRouter()
        scope = main._quota_scope("Groq", api_key="groq-key")
        router._set_cooldown(scope, 60, "tokens per minute (TPM)")
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            # The wait is what clears the window; without moving the clock on,
            # the pool would still be cooling when the route is re-ranked.
            router.pools[scope]["cooldown_until"] = 0.0

        with contextlib.ExitStack() as stack:
            for patcher in self._routes(router, groq=["groq-key"]):
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(
                main, "call_openai_compatible", return_value={"ok": True}
            ))
            stack.enter_context(mock.patch.object(
                main.time, "sleep", side_effect=fake_sleep
            ))
            result, provider = main.call_json_with_providers("prompt", "unit test")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(provider, "Groq key 1")
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 55)
        self.assertLess(sleeps[0], 63)

    def test_a_daily_cooldown_is_not_waited_for(self):
        from quota_router import QuotaAwareRouter

        router = QuotaAwareRouter()
        scope = main._quota_scope("Groq", api_key="groq-key")
        router._set_cooldown(scope, 7200, "daily quota exhausted")
        sleeps = []
        with contextlib.ExitStack() as stack:
            for patcher in self._routes(router, groq=["groq-key"]):
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(
                main.time, "sleep", side_effect=sleeps.append
            ))
            with self.assertRaisesRegex(
                RuntimeError, r"Groq key 1: unavailable \(daily quota exhausted\)"
            ):
                main.call_json_with_providers("prompt", "unit test")
        self.assertEqual(sleeps, [])

    def test_the_minute_hint_is_read_and_a_healthy_error_is_not_retried(self):
        self.assertAlmostEqual(
            main.transient_retry_after(
                RuntimeError("Groq HTTP 429: tokens per minute (TPM). "
                             "Please try again in 23.1075s.")
            ),
            23.1075,
            places=3,
        )
        self.assertIsNone(main.transient_retry_after(
            RuntimeError("Groq HTTP 401: invalid api key")
        ))
        self.assertIsNone(main.transient_retry_after(
            RuntimeError("Gemini HTTP 429: requests per day limit exceeded, "
                         "please retry in 22h37m")
        ))


class EvidenceRecheckOutageTests(unittest.TestCase):
    def test_an_unreachable_recheck_keeps_the_original_verdicts(self):
        verification = {
            "claims": [{"claim": "Ants farm aphids.", "verdict": "unsupported"}],
            "supported": 0,
            "unsupported": 1,
            "contradicted": 0,
        }
        retrieval = {
            "brief": "The ants tend aphids for honeydew.",
            "articles": [{"title": "Aphids", "url": "https://example.org/aphids"}],
            "queries": ["ants farm aphids"],
            "characters": 40,
        }
        with mock.patch.object(
            main.research_module, "gather_claim_evidence", return_value=retrieval
        ), mock.patch.object(
            main, "_verify_claims",
            side_effect=RuntimeError("All configured AI providers failed"),
        ), mock.patch("builtins.print"):
            result = main._retrieve_evidence_for_rejected_claims(
                {"script": "Ants farm aphids."},
                verification,
                {"brief": "brief", "articles": []},
                [{"claim": "Ants farm aphids."}],
            )
        self.assertIs(result, verification)


class CutOffPlanTests(unittest.TestCase):
    """A reasoning model spent the plan's output budget on its own thinking.

    Every provider in one run failed at plan generation: the Groq reply arrived
    with finish_reason "length" and the JSON was cut off mid-sentence, while
    OpenRouter's small reasoning model did the same. Both are pinned here.
    """

    def post_with(self, replies):
        seen = []

        def fake_post(url, headers=None, json=None, timeout=None):
            seen.append(json)
            response = mock.Mock(status_code=200, text="")
            response.json.return_value = replies[min(len(seen) - 1, len(replies) - 1)]
            return response

        return fake_post, seen

    def test_groq_reasoning_model_is_told_to_think_briefly(self):
        copies = [{
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": '{"ok": true}'},
            }],
        }]
        fake_post, seen = self.post_with(copies)
        with mock.patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
                mock.patch.object(main, "_observe_provider_response"):
            main.call_openai_compatible(
                "Groq", "key", "openai/gpt-oss-120b", "prompt"
            )
        self.assertEqual(seen[0]["reasoning_effort"], "low")
        self.assertEqual(seen[0]["max_completion_tokens"], 6000)

    def test_a_cut_off_reply_is_asked_again_instead_of_losing_the_run(self):
        replies = [
            {
                "choices": [{
                    "finish_reason": "length",
                    "message": {"content": '{"title": "The gentle giant", "scenes": ['},
                }],
            },
            {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": '{"title": "The gentle giant"}'},
                }],
            },
        ]
        fake_post, seen = self.post_with(replies)
        with mock.patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
                mock.patch.object(main, "_observe_provider_response"), \
                mock.patch("builtins.print"):
            result = main.call_openai_compatible(
                "Groq", "key", "openai/gpt-oss-120b", "prompt"
            )
        self.assertEqual(result, {"title": "The gentle giant"})
        self.assertEqual(len(seen), 2)
        self.assertIn("cut off", seen[1]["messages"][-1]["content"])

    def test_a_bad_answer_that_was_not_cut_off_still_fails(self):
        replies = [{
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": "I cannot help with that."},
            }],
        }]
        fake_post, seen = self.post_with(replies)
        with mock.patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
                mock.patch.object(main, "_observe_provider_response"), \
                mock.patch("builtins.print"):
            with self.assertRaises(RuntimeError):
                main.call_openai_compatible("Groq", "key", "openai/gpt-oss-120b", "prompt")
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
