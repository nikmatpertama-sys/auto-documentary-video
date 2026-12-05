"""Tahap 5 tests: verifier-outage policy, real readiness and the visual-mix cap.

These tests cover the failure that ended run 46260001196: every visual verifier
failed at once, one model answered "confidence 0.00, no evidence" for a clip it
had actually judged, and the footage stage turned that into a fatal error.
"""

import inspect
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import main
from quota_router import QuotaAwareRouter

PROMPT = (
    "You are a strict documentary footage verifier. "
    "Inspect the attached frames sampled from one candidate video clip. "
    "If uncertain about the actual shot, set false."
)


def plan_with(*scenes):
    return {"title": "unit", "scenes": list(scenes)}


class ZeroVerdictTests(unittest.TestCase):
    """A 0.00 answer is a judgement when it describes the frames it saw."""

    def test_a_specific_zero_verdict_is_substantive(self):
        reason = (
            "The frames show ants walking on a concrete surface, which matches "
            "the source metadata but does not show the requested colony tunnel."
        )
        self.assertTrue(main.is_substantive_visual_verdict(reason, PROMPT))

    def test_an_empty_answer_is_not_substantive(self):
        self.assertFalse(main.is_substantive_visual_verdict("", PROMPT))
        self.assertFalse(main.is_substantive_visual_verdict("no evidence", PROMPT))

    def test_an_echoed_instruction_is_not_substantive(self):
        echoed = (
            "Inspect the attached frames sampled from one candidate video clip. "
            "If uncertain about the actual shot, set false."
        )
        self.assertFalse(main.is_substantive_visual_verdict(echoed, PROMPT))

    def test_a_judged_zero_rejects_the_candidate_without_killing_the_route(self):
        frames = [b"frame-a", b"frame-b"]
        with mock.patch.object(main, "GROQ_KEYS", ["groq-key"]), \
             mock.patch.object(main, "OPENROUTER_KEYS", []), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             mock.patch.object(main, "QUOTA_ROUTER", QuotaAwareRouter()), \
             mock.patch.object(main, "VISION_DISABLED_PROVIDERS", set()), \
             mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}), \
             mock.patch.object(main, "VISION_EMPTY_ANSWERS", {}), \
             mock.patch.object(main, "VISION_ZERO_VERDICTS", {}), \
             mock.patch.object(
                 main, "extract_vision_frames", return_value=frames
             ), \
             mock.patch.object(
                 main,
                 "_verify_with_openai_compatible_vision",
                 return_value=(
                     False,
                     0.0,
                     "The frames show ants on a concrete surface, not the "
                     "requested underground colony.",
                 ),
             ):
            verdict = main.verify_footage_visually(
                "clip.mp4", {"visual_query": "ants inside a colony tunnel", "narration": ""},
                "ants inside a colony tunnel", "ants | ants",
            )
            zero_counts = dict(main.VISION_ZERO_VERDICTS)
            disabled = set(main.VISION_DISABLED_PROVIDERS)
        self.assertFalse(verdict[0])
        self.assertEqual(verdict[1], 0.0)
        self.assertIn("ants on a concrete surface", verdict[2])
        # The route answered, so it stays usable: only the candidate was refused.
        self.assertEqual(list(zero_counts.values()), [1])
        self.assertEqual(disabled, set())


class OutagePolicyTests(unittest.TestCase):
    def test_the_default_policy_isolates_the_scene(self):
        env = dict(os.environ)
        for name in ("VISION_OUTAGE_POLICY", "ENABLE_CODE_VISUALS"):
            env.pop(name, None)
        result = subprocess.run(
            [
                sys.executable, "-c",
                "import main; print(main.VISION_OUTAGE_POLICY, main.ENABLE_CODE_VISUALS)",
            ],
            capture_output=True, text=True, env=env, cwd=os.getcwd(),
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertEqual(result.stdout.split(), ["isolate_scene", "True"])

    def test_disabling_code_visuals_restores_the_fail_closed_policy(self):
        env = dict(os.environ)
        env.pop("VISION_OUTAGE_POLICY", None)
        env["ENABLE_CODE_VISUALS"] = "false"
        result = subprocess.run(
            [
                sys.executable, "-c",
                "import main; print(main.VISION_OUTAGE_POLICY)",
            ],
            capture_output=True, text=True, env=env, cwd=os.getcwd(),
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertEqual(result.stdout.strip(), "fail")

    def test_an_outage_without_code_visuals_cannot_be_isolated(self):
        env = dict(os.environ)
        env["VISION_OUTAGE_POLICY"] = "isolate_scene"
        env["ENABLE_CODE_VISUALS"] = "false"
        result = subprocess.run(
            [
                sys.executable, "-c",
                "import main; print(main.VISION_OUTAGE_POLICY)",
            ],
            capture_output=True, text=True, env=env, cwd=os.getcwd(),
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertEqual(result.stdout.strip(), "fail")

    def test_the_first_outage_does_not_skip_the_next_scene(self):
        with mock.patch.object(main, "VISION_OUTAGE_POLICY", "isolate_scene"), \
             mock.patch.object(main, "ENABLE_CODE_VISUALS", True), \
             mock.patch.object(
                 main, "VISION_OUTAGE_STATE", {"streak": 1, "scenes": [], "detail": ""}
             ):
            self.assertFalse(main.visual_outage_blocks_search())

    def test_repeated_outages_stop_spending_the_footage_budget(self):
        with mock.patch.object(main, "VISION_OUTAGE_POLICY", "isolate_scene"), \
             mock.patch.object(main, "ENABLE_CODE_VISUALS", True), \
             mock.patch.object(
                 main, "VISION_OUTAGE_STATE", {"streak": 2, "scenes": [], "detail": ""}
             ):
            self.assertTrue(main.visual_outage_blocks_search())

    def test_the_fail_policy_never_skips_a_scene(self):
        with mock.patch.object(main, "VISION_OUTAGE_POLICY", "fail"), \
             mock.patch.object(main, "ENABLE_CODE_VISUALS", True), \
             mock.patch.object(
                 main, "VISION_OUTAGE_STATE", {"streak": 9, "scenes": [], "detail": ""}
             ):
            self.assertFalse(main.visual_outage_blocks_search())


class ReadinessStageTests(unittest.TestCase):
    def test_a_later_stage_reuses_the_measurements_instead_of_probing(self):
        router = QuotaAwareRouter()
        with mock.patch.object(main, "GROQ_KEYS", ["groq-key"]), \
             mock.patch.object(main, "OPENROUTER_KEYS", []), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             mock.patch.object(main, "QUOTA_ROUTER", router), \
             mock.patch.object(main, "VISION_DISABLED_PROVIDERS", set()), \
             mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}), \
             mock.patch.object(main, "VISUAL_ROUTE_PROBES", {}), \
             mock.patch.object(main, "PIPELINE_STATE", {}), \
             mock.patch.object(main, "_run_visual_probe") as probe:
            readiness = main.visual_readiness_preflight("footage stage")
        probe.assert_not_called()
        self.assertEqual(readiness["usable_routes"], 1)
        self.assertEqual(readiness["usable"][0]["probe"], "not_checked")


class FramingAndQueryTests(unittest.TestCase):
    """Run 46289836190: a camera demand nobody could satisfy rejected real ants."""

    def test_a_camera_instruction_is_removed_from_the_search_query(self):
        self.assertEqual(
            main.strip_camera_directives("ant colony aerial view"), "ant colony"
        )
        self.assertEqual(
            main.strip_camera_directives("drone shot of a rainforest canopy"),
            "rainforest canopy",
        )

    def test_a_subject_query_is_left_exactly_as_written(self):
        for query in (
            "ant close-up",
            "leafcutter ants carrying leaves macro",
            "ant species diversity",
            "ants marching in line",
        ):
            self.assertEqual(main.strip_camera_directives(query), query)

    def test_a_query_that_is_only_a_camera_instruction_keeps_its_words(self):
        self.assertEqual(main.strip_camera_directives("aerial view"), "aerial view")
        self.assertEqual(main.strip_camera_directives(""), "")

    def test_the_verifier_no_longer_rejects_a_clip_for_its_camera_angle(self):
        source = inspect.getsource(main.verify_footage_visually)
        self.assertNotIn("must show a broad overhead view", source)
        self.assertIn("Never reject a clip only because the shot angle", source)
        self.assertIn("A requested action or behaviour is a bonus", source)
        self.assertIn("video-game footage", source)

    def test_the_scriptwriter_prompt_is_the_operators_mm20_prompt(self):
        # MM20: the master prompt file holds the operator's own script
        # prompt. MM33 Bagian E replaced it with the canonical revision
        # (user-supplied verbatim 2026-12-05): the 160-180 word range
        # and the [**UMUM**: ...] / [**WAH**: ...] fact markers
        # supersede the old 250-word ceiling and bold/underline markup.
        prompt = Path(__file__).with_name("SCRIPTWRITER_MASTER_PROMPT.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("What if", prompt)
        self.assertIn(
            "What would you like to discover next? Let us know in the comments!",
            prompt,
        )
        self.assertIn("160–180 kata", prompt)
        self.assertIn("[**UMUM**:", prompt)
        self.assertIn("[**WAH**:", prompt)
        self.assertIn("VISUAL PLAN", prompt)
        self.assertIn("[[TOPIC]]", prompt)
        self.assertIn("[[RESEARCH_BRIEF]]", prompt)

    def test_groq_json_requests_stay_under_the_free_tier_output_cap(self):
        source = inspect.getsource(main._verify_with_openai_compatible_vision)
        self.assertIn("640 if return_json", source)


class VisualMixTests(unittest.TestCase):
    def test_a_mostly_generated_film_is_stopped(self):
        plan = plan_with(
            {"narration": "a", "code_visual": {"visual_type": "chart"}},
            {"narration": "b", "code_visual": {"visual_type": "chart"}},
            {"narration": "c", "media_file": "clip.mp4"},
        )
        with mock.patch.object(main, "PIPELINE_STATE", {}):
            with self.assertRaises(RuntimeError) as context:
                main.enforce_code_visual_share(plan, max_share=0.5)
        self.assertIn("MAX_CODE_VISUAL_SHARE", str(context.exception))

    def test_a_film_with_mostly_real_footage_passes(self):
        plan = plan_with(
            {"narration": "a", "media_file": "clip1.mp4"},
            {"narration": "b", "media_file": "clip2.mp4"},
            {"narration": "c", "code_visual": {"visual_type": "chart"}},
        )
        with mock.patch.object(main, "PIPELINE_STATE", {}):
            summary = main.enforce_code_visual_share(plan, max_share=0.6)
        self.assertAlmostEqual(summary["share"], 1 / 3)
        self.assertEqual(summary["footage"], 2)

    def test_a_documented_outage_delivers_a_degraded_film_instead_of_nothing(self):
        plan = plan_with(
            {"narration": "a", "code_visual": {"visual_type": "chart"}},
            {"narration": "b", "code_visual": {"visual_type": "chart"}},
            {"narration": "c", "code_visual": {"visual_type": "chart"}},
        )
        state = {
            "visual_outage": {
                "policy": "isolate_scene",
                "scenes": [1, 2, 3],
                "detail": "All visual AI routes are disabled or cooling down.",
            }
        }
        with mock.patch.object(main, "PIPELINE_STATE", state):
            summary = main.enforce_code_visual_share(plan, max_share=0.6)
        # The run continues, but the film is never reported as a normal mix.
        self.assertTrue(summary["degraded"])
        self.assertEqual(summary["outage_scenes"], [1, 2, 3])
        self.assertIn("verifier stack was unavailable", summary["degraded_reason"])
        self.assertEqual(state["code_visual_share"]["degraded"], True)
        self.assertEqual(state["code_visual_share"]["share"], 1.0)

    def test_an_outage_for_other_scenes_does_not_excuse_the_share(self):
        plan = plan_with(
            {"narration": "a", "code_visual": {"visual_type": "chart"}},
            {"narration": "b", "code_visual": {"visual_type": "chart"}},
            {"narration": "c", "code_visual": {"visual_type": "chart"}},
        )
        state = {"visual_outage": {"policy": "isolate_scene", "scenes": []}}
        with mock.patch.object(main, "PIPELINE_STATE", state):
            with self.assertRaises(RuntimeError) as context:
                main.enforce_code_visual_share(plan, max_share=0.6)
        self.assertIn("MAX_CODE_VISUAL_SHARE", str(context.exception))

    def test_the_limit_is_recorded_even_when_it_passes(self):
        plan = plan_with({"narration": "a", "media_file": "clip.mp4"})
        state = {}
        with mock.patch.object(main, "PIPELINE_STATE", state):
            main.enforce_code_visual_share(plan, max_share=0.6)
        self.assertEqual(state["code_visual_share"]["generated"], 0)
        self.assertEqual(state["code_visual_share"]["max_share"], 0.6)


class ReadinessTests(unittest.TestCase):
    """Readiness must rest on a real check, not only on a secret existing."""

    def readiness(self, **patches):
        router = QuotaAwareRouter()
        context = [
            mock.patch.object(main, "GROQ_KEYS", ["groq-key"]),
            mock.patch.object(main, "OPENROUTER_KEYS", []),
            mock.patch.object(main, "GEMINI_KEYS", []),
            mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []),
            mock.patch.object(main, "QUOTA_ROUTER", router),
            mock.patch.object(main, "VISION_DISABLED_PROVIDERS", set()),
            mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}),
            mock.patch.object(main, "VISUAL_ROUTE_PROBES", {}),
            mock.patch.object(main, "PIPELINE_STATE", {}),
        ]
        for name, value in patches.items():
            context.append(mock.patch.object(main, name, value))
        for item in context:
            item.start()
            self.addCleanup(item.stop)
        return main.visual_readiness_preflight(
            "unit test", fail_closed=False, probe=True
        ), router

    def test_a_successful_probe_makes_the_route_usable(self):
        with mock.patch.object(
            main, "_run_visual_probe",
            return_value={"status": "ok", "category": None, "detail": "answered"},
        ):
            readiness, _router = self.readiness()
        self.assertEqual(readiness["usable_routes"], 1)
        self.assertEqual(readiness["usable"][0]["probe"], "ok")

    def test_a_failed_probe_blocks_the_route(self):
        with mock.patch.object(
            main, "_run_visual_probe",
            return_value={
                "status": "failed", "category": main.FAILURE_CREDENTIAL,
                "detail": "HTTP 401: credential is rejected",
            },
        ):
            readiness, _router = self.readiness()
        self.assertEqual(readiness["usable_routes"], 0)
        self.assertIn("readiness probe failed", readiness["blocked"][0]["reason"])

    def test_a_measured_allowance_below_the_floor_blocks_the_route(self):
        with mock.patch.object(
            main, "_run_visual_probe",
            return_value={"status": "ok", "category": None, "detail": "answered"},
        ):
            readiness, router = self.readiness()
            scope = main._quota_scope("Groq", api_key="groq-key")
            router._pool(scope)["remaining_ratio"] = 0.005
            main.VISUAL_ROUTE_PROBES.clear()
            readiness = main.visual_readiness_preflight(
                "unit test", fail_closed=False, probe=True
            )
        self.assertEqual(readiness["usable_routes"], 0)
        self.assertIn("measured remaining allowance", readiness["blocked"][0]["reason"])

    def test_a_model_missing_from_the_live_catalogue_is_blocked(self):
        with mock.patch.object(main, "GROQ_KEYS", []), \
             mock.patch.object(main, "OPENROUTER_KEYS", ["or-key"]), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             mock.patch.object(main, "QUOTA_ROUTER", QuotaAwareRouter()), \
             mock.patch.object(main, "VISION_DISABLED_PROVIDERS", set()), \
             mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}), \
             mock.patch.object(main, "VISUAL_ROUTE_PROBES", {}), \
             mock.patch.object(main, "PIPELINE_STATE", {}), \
             mock.patch.object(main, "openrouter_model_listed", return_value=False), \
             mock.patch.object(
                 main, "_run_visual_probe",
                 return_value={"status": "ok", "category": None, "detail": "answered"},
             ):
            readiness = main.visual_readiness_preflight(
                "unit test", fail_closed=False, probe=True
            )
        self.assertEqual(readiness["usable_routes"], 0)
        self.assertIn("not in the live OpenRouter catalogue", readiness["blocked"][0]["reason"])

    def test_the_dead_model_message_never_contains_the_key(self):
        secret = "sk-or-v1-very-secret-value"
        with mock.patch.object(main, "GROQ_KEYS", []), \
             mock.patch.object(main, "OPENROUTER_KEYS", [secret]), \
             mock.patch.object(main, "GEMINI_KEYS", []), \
             mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []), \
             mock.patch.object(main, "QUOTA_ROUTER", QuotaAwareRouter()), \
             mock.patch.object(main, "VISION_DISABLED_PROVIDERS", set()), \
             mock.patch.object(main, "VISION_PROVIDER_COOLDOWN_UNTIL", {}), \
             mock.patch.object(main, "VISUAL_ROUTE_PROBES", {}), \
             mock.patch.object(main, "PIPELINE_STATE", {}), \
             mock.patch.object(main, "openrouter_model_listed", return_value=False):
            readiness = main.visual_readiness_preflight(
                "unit test", fail_closed=False, probe=True
            )
        self.assertNotIn(secret, str(readiness))


if __name__ == "__main__":
    unittest.main()
