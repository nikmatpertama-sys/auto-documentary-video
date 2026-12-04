"""MM21 regression tests: Fase A must call providers in TEXT mode.

Production run 47144019001 (topic "ubur ubur raksasa", 2026-12-03) rejected
its draft twice with "DOCUMENTARY TITLE is empty / implausibly short / no
sentences": generate_script_package used call_json_with_providers, whose
system prompt forces exactly one JSON object, while the operator master
prompt's contract is a sectioned TEXT document. The model obeyed the system
prompt, answered JSON, and the section parser found no headers at all.

These tests pin the fix: a text-mode provider path (neutral system prompt,
raw reply returned unparsed), generate_script_package using it, the raw
reply being logged when a draft is rejected, and the JSON path keeping its
exact old behaviour. All provider traffic is mocked.
"""

import contextlib
import io
import unittest
from unittest import mock

import main
import mm20_script as phase_a

SECTIONED_ANSWER = """DOCUMENTARY TITLE:
The Giant Drifters

DOCUMENTARY SCRIPT:
What if a creature with no brain could outlive every empire on Earth? **Giant jellyfish drift on ocean currents, pulsing gently to move through the water.** **<u>Some giant jellyfish grow bells wider than a doorway and trail tentacles longer than a blue whale.</u>** What would you like to discover next? Let us know in the comments!

WORD COUNT:
47

MOOD:
wondrous

SOURCES & REFERENCES:
- Kalimat 2: Wikipedia — Jellyfish (https://en.wikipedia.org/wiki/Jellyfish)
- Kalimat 3: Wikipedia — Jellyfish (https://en.wikipedia.org/wiki/Jellyfish)

SENTENCE & VISUAL PLAN:
1. What if a creature with no brain could outlive every empire on Earth?
   Sumber: Wikipedia — Jellyfish (https://en.wikipedia.org/wiki/Jellyfish)
   Visual: Giant jellyfish silhouette drifting in deep blue water
2. Giant jellyfish drift on ocean currents, pulsing gently to move through the water.
   Sumber: Wikipedia — Jellyfish (https://en.wikipedia.org/wiki/Jellyfish)
   Visual: Jellyfish pulsing through open ocean
3. Some giant jellyfish grow bells wider than a doorway and trail tentacles longer than a blue whale.
   Sumber: Wikipedia — Jellyfish (https://en.wikipedia.org/wiki/Jellyfish)
   Visual: Huge jellyfish bell with long trailing tentacles
4. What would you like to discover next? Let us know in the comments!
   Sumber: Wikipedia — Jellyfish (https://en.wikipedia.org/wiki/Jellyfish)
   Visual: Jellyfish drifting toward the light, berbagi klip dengan kalimat sebelumnya
"""

JSON_SHAPED_ANSWER = (
    '{"documentary_title": "Giant Jellyfish", '
    '"documentary_script": "What if the ocean hid a giant?"}'
)

NO_CLAIMS = {"claims": [], "non_factual": [], "provider": "mock", "error": None}


class GenerationUsesTextModeTests(unittest.TestCase):
    def test_sectioned_text_answer_parses_into_a_package(self):
        def fake_call(prompt, label="", prefer=()):
            return SECTIONED_ANSWER, "MockProvider"

        with mock.patch.object(phase_a.main, "call_text_with_providers", fake_call), \
                mock.patch.object(phase_a.main, "analyse_script_claims",
                                  return_value=dict(NO_CLAIMS)):
            package = phase_a.generate_script_package(
                "ubur ubur raksasa", {"brief": "brief"}, attempts=2
            )
        self.assertEqual(package["title"], "The Giant Drifters")
        self.assertEqual(package["provider"], "MockProvider")
        self.assertEqual(package["sentence_count"], 5)
        self.assertEqual(
            package["word_count"], phase_a.count_words(package["script_clean"])
        )
        self.assertGreaterEqual(package["word_count"], 10)
        self.assertLessEqual(package["word_count"], 250)
        self.assertTrue(package["script_clean"].endswith(phase_a.COMMENT_CTA))

    def test_json_shaped_answer_is_rejected_and_raw_reply_is_logged(self):
        def fake_call(prompt, label="", prefer=()):
            return JSON_SHAPED_ANSWER, "MockProvider"

        output = io.StringIO()
        with mock.patch.object(phase_a.main, "call_text_with_providers", fake_call), \
                contextlib.redirect_stdout(output):
            with self.assertRaises(RuntimeError):
                phase_a.generate_script_package(
                    "ubur ubur raksasa", {"brief": "brief"}, attempts=2
                )
        logged = output.getvalue()
        # The exact production symptom: the section parser found nothing.
        self.assertIn("DOCUMENTARY TITLE is empty", logged)
        # And the head of the raw reply is in the log, so the cause (a JSON
        # object instead of the sectioned document) is visible, not guessed.
        self.assertIn('{"documentary_title": "Giant Jellyfish"', logged)


class ProviderModeTests(unittest.TestCase):
    """Payload-level proof, following the test_mm7 fake-post pattern."""

    def post_with(self, replies):
        seen = []

        def fake_post(url, headers=None, json=None, timeout=None):
            seen.append(json)
            response = mock.Mock(status_code=200, text="")
            response.json.return_value = replies[min(len(seen) - 1, len(replies) - 1)]
            return response

        return fake_post, seen

    def reply(self, content, finish="stop"):
        return {"choices": [{"finish_reason": finish,
                             "message": {"content": content}}]}

    def test_json_mode_still_forces_json_and_parses(self):
        fake_post, seen = self.post_with([self.reply('{"ok": true}')])
        with mock.patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
                mock.patch.object(main, "_observe_provider_response"):
            result = main.call_openai_compatible("Groq", "key", "model-x", "prompt")
        self.assertEqual(result, {"ok": True})
        system = seen[0]["messages"][0]["content"]
        self.assertEqual(system, main.JSON_SYSTEM_PROMPT)
        self.assertIn("Return only one valid JSON object", system)

    def test_text_mode_returns_the_raw_reply_unparsed(self):
        raw = "DOCUMENTARY TITLE:\nThe Giant Drifters\n"
        fake_post, seen = self.post_with([self.reply(raw)])
        with mock.patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
                mock.patch.object(main, "_observe_provider_response"):
            result = main.call_openai_compatible(
                "Groq", "key", "model-x", "prompt", raw_text=True
            )
        self.assertEqual(result, raw)
        system = seen[0]["messages"][0]["content"]
        self.assertEqual(system, main.TEXT_SYSTEM_PROMPT)
        self.assertNotIn("valid JSON object", system)

    def test_text_mode_cut_off_reply_is_asked_again_as_a_document(self):
        replies = [
            self.reply("DOCUMENTARY TITLE:\nThe Giant", finish="length"),
            self.reply("DOCUMENTARY TITLE:\nThe Giant Drifters\n"),
        ]
        fake_post, seen = self.post_with(replies)
        with mock.patch.object(main, "post_with_transient_retry", side_effect=fake_post), \
                mock.patch.object(main, "_observe_provider_response"), \
                mock.patch("builtins.print"):
            result = main.call_openai_compatible(
                "Groq", "key", "model-x", "prompt", raw_text=True
            )
        self.assertEqual(result, "DOCUMENTARY TITLE:\nThe Giant Drifters\n")
        self.assertEqual(len(seen), 2)
        retry_prompt = seen[1]["messages"][-1]["content"]
        self.assertIn("complete document", retry_prompt)
        self.assertNotIn("complete JSON object", retry_prompt)


class RouterModeTests(unittest.TestCase):
    """The shared quota router must pass the mode through to the providers."""

    def _routes(self, router):
        return [
            mock.patch.object(main, "GROQ_KEYS", ["groq-key"]),
            mock.patch.object(main, "OPENROUTER_KEYS", []),
            mock.patch.object(main, "GEMINI_KEYS", []),
            mock.patch.object(main, "CLOUDFLARE_CREDENTIALS", []),
            mock.patch.object(main, "QUOTA_ROUTER", router),
        ]

    def _call_with_fake_provider(self, helper):
        from quota_router import QuotaAwareRouter

        captured = {}

        def fake_call(provider, api_key, model, prompt, raw_text=False):
            captured["raw_text"] = raw_text
            return "RAW DOCUMENT" if raw_text else {"ok": True}

        with contextlib.ExitStack() as stack:
            for patcher in self._routes(QuotaAwareRouter()):
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(
                main, "call_openai_compatible", side_effect=fake_call
            ))
            result = helper("prompt", "unit test")
        return result, captured

    def test_text_helper_reaches_providers_in_text_mode(self):
        (result, provider), captured = self._call_with_fake_provider(
            main.call_text_with_providers
        )
        self.assertEqual(result, "RAW DOCUMENT")
        self.assertEqual(provider, "Groq key 1")
        self.assertIs(captured["raw_text"], True)

    def test_json_helper_still_reaches_providers_in_json_mode(self):
        (result, provider), captured = self._call_with_fake_provider(
            main.call_json_with_providers
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(provider, "Groq key 1")
        self.assertIs(captured["raw_text"], False)


if __name__ == "__main__":
    unittest.main()
