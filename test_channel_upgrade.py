"""Tests for the channel-upgrade pass: narrator, CTA, dark plate, macro, stills."""

import unittest
from unittest import mock

import main
import reference_media
import script_cta


class PlaylistCtaTests(unittest.TestCase):
    def test_the_closing_line_names_the_playlist(self):
        cta = script_cta.build_cta("en", topic="Ant colony life cycle")
        self.assertIn("playlist", cta.lower())
        self.assertIn("The Bigger Picture in 1 Minute", cta)
        self.assertTrue(script_cta.is_cta_sentence(cta))

    def test_a_follow_and_comment_line_is_not_a_cta_anymore(self):
        self.assertFalse(
            script_cta.is_cta_sentence(
                "Follow for more documentaries like this, and tell us in the comments."
            )
        )

    def test_indonesian_cta_names_the_same_playlist(self):
        cta = script_cta.build_cta("id", topic="Siklus kehidupan semut")
        self.assertIn("playlist The Bigger Picture in 1 Minute", cta)
        self.assertTrue(script_cta.is_cta_sentence(cta))

    def test_a_script_ending_in_the_playlist_line_is_kept(self):
        narrations = [
            "Ants live in colonies.",
            "Check out our playlist The Bigger Picture in 1 Minute for the next story.",
        ]
        kept, info = script_cta.enforce_cta(narrations, "en")
        self.assertEqual(info["source"], "script")
        self.assertEqual(kept[-1], narrations[-1])


class NamedNarratorTests(unittest.TestCase):
    def test_keenan_is_the_default_narrator(self):
        with mock.patch.object(main, "SPEECHIFY_VOICE_NAME", "keenan"):
            with mock.patch.object(main, "_speechify_voice_named", return_value="catalog_keenan"):
                with mock.patch.object(main, "_speechify_choose_voice", return_value=""):
                    candidates = main._speechify_voice_candidates(["key"])
        self.assertEqual(candidates[0], "catalog_keenan")

    def test_guessed_ids_are_tried_when_the_catalogue_is_unreadable(self):
        with mock.patch.object(main, "SPEECHIFY_VOICE_NAME", "keenan"):
            with mock.patch.object(main, "_speechify_voice_named", return_value=""):
                ids = main._speechify_named_voice_ids(["key"])
        self.assertIn("keenan_32", ids)
        self.assertIn("keenan", ids)

    def test_the_calm_voice_scoring_does_not_replace_a_named_narrator(self):
        with mock.patch.object(main, "SPEECHIFY_VOICE_NAME", "keenan"):
            with mock.patch.object(main, "_speechify_voice_named", return_value="keenan_id"):
                self.assertEqual(main._speechify_choose_voice(["key"]), "keenan_id")


class DarkPlateTests(unittest.TestCase):
    def test_whole_frame_fit_uses_a_dark_plate_not_a_blur(self):
        scene_info = {"width": 1920, "height": 1080, "aspect_ratio": 16 / 9}
        plan = {"mode": main.WHOLE_FRAME_FIT_MODE}
        with mock.patch.object(main, "ffprobe_video_info", return_value=scene_info):
            with mock.patch.object(main, "ffprobe_duration", return_value=30.0):
                with mock.patch.object(main, "run") as run_mock:
                    main.render_footage_scene("clip.mp4", 4.0, "out.mp4", smart_crop_plan=plan)
        command = " ".join(run_mock.call_args[0][0])
        self.assertNotIn("gblur", command)
        self.assertIn("color=c=0x0B0B0D", command)
        self.assertIn("overlay=(W-w)/2:(H-h)/2", command)


class VisualVerdictPromptTests(unittest.TestCase):
    def test_the_cloudflare_example_number_is_not_zero(self):
        prompt = main.cloudflare_verification_prompt("ant nest entrance")
        self.assertIn("ant nest entrance", prompt)
        self.assertNotIn('"confidence": 0.0', prompt)
        self.assertIn('"confidence": 0.9', prompt)

    def test_a_positive_verdict_with_a_copied_zero_is_kept(self):
        score = main.positive_confidence_without_a_number(
            True, 0.0, "a large group of ants on the ground",
            "do these frames show ants?",
        )
        self.assertEqual(score, main.VISION_MIN_CONFIDENCE)

    def test_a_negative_zero_is_still_a_rejection(self):
        score = main.positive_confidence_without_a_number(
            False, 0.0, "a person in a white shirt is shown instead",
            "do these frames show ants?",
        )
        self.assertEqual(score, 0.0)

    def test_a_short_specific_rejection_is_a_judgement(self):
        self.assertTrue(main.is_substantive_visual_verdict(
            "no winged alates visible",
            "do these frames show winged alates?",
        ))

    def test_a_short_echo_is_not_a_judgement(self):
        self.assertFalse(main.is_substantive_visual_verdict(
            "do these frames show",
            "do these frames show winged alates?",
        ))

    def test_an_empty_zero_answer_is_not_promoted(self):
        score = main.positive_confidence_without_a_number(True, 0.0, "", "show ants")
        self.assertEqual(score, 0.0)


class MacroPreferenceTests(unittest.TestCase):
    def test_small_subjects_ask_for_macro_footage(self):
        self.assertTrue(main.wants_macro_footage("ant colony life cycle"))
        self.assertTrue(main.wants_macro_footage("lebah mencari madu"))
        self.assertFalse(main.wants_macro_footage("volcano eruption"))

    def test_macro_metadata_is_recognised(self):
        self.assertTrue(main.candidate_is_macro({"title": "Macro shot of an ant"}))
        self.assertTrue(main.candidate_is_macro({"tags": "insect close-up"}))
        self.assertFalse(main.candidate_is_macro({"title": "Ant colony from a distance"}))

    def test_macro_candidates_win_for_a_small_subject(self):
        wide = (0.9, {"source": "Wikimedia Commons", "title": "Ant mound in a field"}, "ant")
        macro = (0.9, {"source": "Wikimedia Commons", "title": "Macro view of ants"}, "ant macro")
        ranked = main.rank_footage_candidates_by_source([wide, macro], prefer_macro=True)
        self.assertIs(ranked[0][1], macro[1])


class ReferenceImageLicenceTests(unittest.TestCase):
    def test_usable_licences(self):
        for label in ("CC0", "Public domain", "CC BY 4.0", "CC BY-SA 4.0"):
            self.assertTrue(reference_media.licence_is_usable(label), label)

    def test_blocked_licences(self):
        for label in ("CC BY-NC 4.0", "CC BY-ND", "All rights reserved", "Fair use", ""):
            self.assertFalse(reference_media.licence_is_usable(label), label)

    def test_attribution_names_the_source_and_licence(self):
        credit = reference_media.attribution({
            "title": "World War I map",
            "author": "Some Author",
            "license": "CC BY-SA 4.0",
            "source": "Wikimedia Commons",
        })
        self.assertIn("Some Author", credit)
        self.assertIn("CC BY-SA 4.0", credit)
        self.assertIn("Wikimedia Commons", credit)


if __name__ == "__main__":
    unittest.main()
