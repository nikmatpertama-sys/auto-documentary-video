"""MM33 Bagian A + C tests: the dedicated context veto and cutaways.

The MM32 context gate died silently in production (run 47424285897):
the fields were folded into the main relevance verdict and providers
never returned them. MM33's locked design is a SEPARATE vision call
per checked candidate with a full veto, the required context derived
from the sentence's own connector words, stills checked too, a cap of
3 checks per group, and an outage that flags + degrades instead of
passing silently. All vision calls are faked here.
"""

import unittest
from unittest import mock

import main
import produce

CLEAN = {"contains_logo_or_dominant_text": False,
         "scene_context": "nature", "confidence": 0.9, "provider": "Fake"}
LOGO = {"contains_logo_or_dominant_text": True,
        "scene_context": "indoor_other", "confidence": 0.95,
        "provider": "Fake"}
SOUP = {"contains_logo_or_dominant_text": False,
        "scene_context": "food_kitchen", "confidence": 0.9,
        "provider": "Fake"}


def _alt(name, confidence=0.8):
    return {
        "file": f"/footage/{name}.mp4", "source": "Pexels", "id": name,
        "confidence": confidence, "page_url": "https://example.org",
        "creator": "Cam", "license": "CC0", "license_info": {},
        "license_reuse_confirmed": True, "vision_reason": "Visible subject: ants.",
        "vision_provider": "Fake", "query": "ants",
    }


def _scene(narration, numbers, alternates=(), visual_type="footage"):
    return {
        "narration": narration,
        "mm20_sentence_numbers": list(numbers),
        "media_file": "/footage/winner.mp4",
        "visual_type": visual_type,
        "source": "Pexels",
        "visual_verification": {"status": "approved", "confidence": 0.9},
        "footage_best_of": {"alternates": list(alternates)},
    }


def _run_stage(plan, replies, kinds=("footage",), state=None):
    queue = list(replies)

    def fake_check(frames):
        return queue.pop(0) if queue else None

    with mock.patch.object(
        produce, "_context_frames_for", return_value=[b"\xff\xd8"]
    ):
        return produce.run_context_veto_stage(
            plan, kinds=kinds, state=state, check_fn=fake_check
        )


class RequiredContextTests(unittest.TestCase):
    def test_culinary_connectors_demand_food(self):
        self.assertEqual(
            main.required_context_for_text(
                "The mushroom soup is simmered with herbs."
            ), "food")
        self.assertEqual(
            main.required_context_for_text(
                "Jamur ini biasa dimasak menjadi sup dan kaldu."
            ), "food")
        self.assertEqual(
            main.required_context_for_text(
                "It is served as a broth in winter."
            ), "food")

    def test_no_connector_means_natural_context(self):
        self.assertEqual(
            main.required_context_for_text(
                "The fungus invades the insect and grows inside its body."
            ), "natural")
        self.assertEqual(
            main.required_context_for_text(
                "Jamur ini tumbuh di batang kayu yang membusuk."
            ), "natural")


class ReplyParsingTests(unittest.TestCase):
    def test_valid_reply_parses(self):
        parsed = main.parse_context_check_reply({
            "contains_logo_or_dominant_text": False,
            "scene_context": "nature", "confidence": 0.9,
        })
        self.assertEqual(parsed["scene_context"], "nature")

    def test_empty_and_malformed_replies_are_none(self):
        self.assertIsNone(main.parse_context_check_reply({}))
        self.assertIsNone(main.parse_context_check_reply(None))
        self.assertIsNone(main.parse_context_check_reply({
            "contains_logo_or_dominant_text": False,
            "scene_context": "somewhere", "confidence": 0.9,
        }))
        self.assertIsNone(main.parse_context_check_reply({
            "contains_logo_or_dominant_text": "no",
            "scene_context": "nature", "confidence": 0.9,
        }))


class VetoReasonTests(unittest.TestCase):
    def test_logo_is_always_dirty(self):
        self.assertIn("logo_or_dominant_text",
                      main.context_veto_reason("natural", LOGO))
        self.assertIn("logo_or_dominant_text",
                      main.context_veto_reason("food", LOGO))

    def test_food_clip_under_a_nature_sentence_is_dirty(self):
        self.assertIn("context_mismatch",
                      main.context_veto_reason("natural", SOUP))

    def test_nature_clip_under_a_food_sentence_is_dirty(self):
        self.assertIn("context_mismatch",
                      main.context_veto_reason("food", CLEAN))

    def test_matching_contexts_are_clean(self):
        self.assertIsNone(main.context_veto_reason("natural", CLEAN))
        self.assertIsNone(main.context_veto_reason("food", SOUP))


class VetoStageTests(unittest.TestCase):
    def test_veto_promotes_the_next_candidate(self):
        scene = _scene(
            "The fungus invades the insect and grows inside its body.",
            [3], alternates=[_alt("alt1")],
        )
        plan = {"scenes": [scene]}
        state = _run_stage(plan, [LOGO, CLEAN])
        self.assertEqual(scene["media_file"], "/footage/alt1.mp4")
        self.assertEqual(state["checks_performed"], 2)
        self.assertEqual(len(state["veto_log"]), 1)
        self.assertIn("logo_or_dominant_text",
                      state["veto_log"][0]["reason"])
        self.assertEqual(len(state["promotions"]), 1)
        self.assertEqual(state["cleared"], [])

    def test_clean_winner_is_kept_with_one_check(self):
        scene = _scene("Ants march across the forest floor.", [1])
        state = _run_stage({"scenes": [scene]}, [CLEAN])
        self.assertEqual(scene["media_file"], "/footage/winner.mp4")
        self.assertEqual(state["checks_performed"], 1)
        self.assertEqual(state["veto_log"], [])

    def test_all_dirty_clears_the_group_for_the_fallback_ladder(self):
        scene = _scene(
            "The fungus invades the insect and grows inside its body.",
            [3], alternates=[_alt("alt1"), _alt("alt2")],
        )
        state = _run_stage({"scenes": [scene]}, [SOUP, SOUP, SOUP])
        self.assertNotIn("media_file", scene)
        self.assertEqual(state["cleared"], [[3]])
        self.assertEqual(len(state["veto_log"]), 3)

    def test_cap_of_three_checks_stops_the_iteration(self):
        scene = _scene(
            "The fungus invades the insect and grows inside its body.",
            [3], alternates=[_alt("a1"), _alt("a2"), _alt("a3")],
        )
        state = _run_stage({"scenes": [scene]}, [LOGO, LOGO, LOGO, CLEAN])
        # Three candidates checked (winner + 2 alternates); the third
        # alternate is never reached even though a clean reply waited.
        self.assertEqual(state["checks_performed"], 3)
        self.assertEqual(state["cleared"], [[3]])

    def test_checker_outage_flags_and_keeps_the_clip(self):
        scene = _scene("Ants march across the forest floor.", [1])
        state = _run_stage({"scenes": [scene]}, [None])
        self.assertEqual(scene["media_file"], "/footage/winner.mp4")
        self.assertEqual(state["checks_performed"], 0)
        self.assertEqual(len(state["unchecked"]), 1)
        self.assertEqual(state["cleared"], [])

    def test_vetoed_still_is_cleared_for_the_neighbour_merge(self):
        scene = _scene(
            "The fungus invades the insect and grows inside its body.",
            [3], visual_type="reference_image",
        )
        state = _run_stage(
            {"scenes": [scene]}, [SOUP], kinds=("reference_image",)
        )
        self.assertNotIn("media_file", scene)
        self.assertEqual(state["cleared"], [[3]])

    def test_culinary_sentence_keeps_its_soup_clip(self):
        scene = _scene("The mushroom soup is simmered slowly with herbs.", [4])
        state = _run_stage({"scenes": [scene]}, [SOUP])
        self.assertEqual(scene["media_file"], "/footage/winner.mp4")
        self.assertEqual(state["veto_log"], [])


class CutawayTests(unittest.TestCase):
    EVENTS = [{"start": float(i * 5), "end": float(i * 5 + 5)}
              for i in range(4)]  # 4 sentences x 5s

    def _plan(self, alternates):
        scene = _scene("Ants march and climb for a long while.",
                       [1, 2], alternates=alternates)
        return {"scenes": [scene]}, scene

    def test_long_group_gets_a_checked_second_clip(self):
        plan, scene = self._plan([_alt("alt1")])
        state = produce._new_context_state()
        with mock.patch.object(
            produce, "_context_frames_for", return_value=[b"\xff\xd8"]
        ):
            records = produce.assign_cutaways(
                plan, self.EVENTS, state=state,
                check_fn=lambda frames: CLEAN,
            )
        self.assertEqual(scene["cutaway_file"], "/footage/alt1.mp4")
        self.assertEqual(records[0]["status"], "second_clip")
        self.assertEqual(state["checks_performed"], 1)

    def test_dirty_runner_up_falls_back_to_a_flagged_range_jump(self):
        plan, scene = self._plan([_alt("alt1")])
        with mock.patch.object(
            produce, "_context_frames_for", return_value=[b"\xff\xd8"]
        ):
            records = produce.assign_cutaways(
                plan, self.EVENTS, check_fn=lambda frames: SOUP,
            )
        self.assertNotIn("cutaway_file", scene)
        self.assertEqual(records[0]["status"], "same_clip_range_jump")

    def test_short_group_needs_no_cutaway(self):
        plan, scene = self._plan([_alt("alt1")])
        scene["mm20_sentence_numbers"] = [1]
        events = [{"start": 0.0, "end": 5.0}]
        records = produce.assign_cutaways(
            plan, events, check_fn=lambda frames: CLEAN,
        )
        self.assertEqual(records, [])

    def test_vetoed_alternate_is_never_used_as_cutaway(self):
        plan, scene = self._plan([_alt("alt1"), _alt("alt2")])
        state = produce._new_context_state()
        plan["scenes"][0]["footage_best_of"]["alternates"].append(_alt("alt3"))
        with mock.patch.object(
            produce, "_context_frames_for", return_value=[b"\xff\xd8"]
        ):
            replies = iter([LOGO, LOGO, CLEAN])
            state = produce.run_context_veto_stage(
                plan, state=state,
                check_fn=lambda frames: next(replies),
            )
            records = produce.assign_cutaways(
                plan, self.EVENTS, state=state,
                check_fn=lambda frames: CLEAN,
            )
        # The veto stage promoted alt2 (winner + alt1 were dirty).
        self.assertEqual(scene["media_file"], "/footage/alt2.mp4")
        # The per-group cap of 3 checks is now exhausted, so alt3 may
        # NOT be checked for the cutaway: the group falls back to a
        # flagged same-clip range jump instead of spending a 4th check.
        self.assertNotIn("cutaway_file", scene)
        self.assertEqual(records[0]["status"], "same_clip_range_jump")
        self.assertEqual(state["checks_performed"], 3)


class GateTests(unittest.TestCase):
    def test_zero_context_checks_fail_the_gate(self):
        plan = {
            "scenes": [],
            "mm20": {"sentence_count": 0},
            "mm33_context": {"checks_performed": 0, "veto_log": [],
                             "unchecked": []},
        }
        gates = produce.mm20_quality_gates(plan, None)
        statuses = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(statuses["mm33_context_checks_performed"], "fail")

    def test_contiguous_single_clip_group_fails_the_cutaway_gate(self):
        plan = {
            "scenes": [{"mm20_sentence_numbers": [1, 2]}],
            "mm20": {"sentence_count": 2},
            "mm33_cutaways": [{
                "scene": 1, "sentences": [1, 2], "vo_seconds": 12.0,
                "status": "same_clip_range_jump",
            }],
            "edit_shots": [
                {"scene": 1, "source": "a.mp4", "in_point": 0.0,
                 "source_end": 6.0, "motion": "push_in"},
                {"scene": 1, "source": "a.mp4", "in_point": 6.0,
                 "source_end": 12.0, "motion": "static"},
            ],
        }
        gates = produce.mm20_quality_gates(plan, None)
        statuses = {c["check"]: c["status"] for c in gates["checks"]}
        self.assertEqual(statuses["mm33_cutaway_groups"], "fail")


if __name__ == "__main__":
    unittest.main()
