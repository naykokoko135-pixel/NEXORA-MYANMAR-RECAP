"""The CI gates themselves: key smoke test and output checks (HTTP scripted; these tests contact no provider)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import key_audit, output_checks

OK = {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}


def reply(status, body=None):
    r = mock.Mock(status_code=status, text=json.dumps(body or {}))
    r.json.return_value = body or {}
    return r


class KeyAuditTests(unittest.TestCase):
    def run_audit(self, env, post):
        lines = []
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(key_audit.requests, "post", side_effect=post):
            return key_audit.audit_gemini(lines.append), "\n".join(lines)

    def test_thinking_models_get_enough_output_budget_to_answer(self):
        def post(url, headers=None, json=None, timeout=None):
            if json["generationConfig"]["maxOutputTokens"] < 64:
                return reply(200, {"candidates": [{"finishReason": "MAX_TOKENS", "content": {}}]})
            return reply(200, OK)

        code, text = self.run_audit({"GEMINI_API_KEY": "secret-key-value-1"}, post)
        self.assertEqual(code, 0)
        self.assertIn("4/4 model checks passed", text)
        self.assertNotIn("secret-key-value-1", text)

    def test_duplicate_secret_is_not_charged_twice_and_quota_id_is_shown(self):
        body = {"error": {"details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}
        post = mock.Mock(return_value=reply(429, body))
        code, text = self.run_audit({"GEMINI_API_KEY_1": "same-key-0000", "GEMINI_API_KEY": "same-key-0000"}, post)
        self.assertEqual((code, post.call_count), (1, 4))
        self.assertIn("PerProjectPerModel", text)

    def test_no_key_is_exit_code_2(self):
        self.assertEqual(self.run_audit({}, mock.Mock())[0], 2)


    def test_text_audit_checks_each_configured_key_slot_and_every_model(self):
        env = {"CLOUDFLARE_ACCOUNT_ID": "account-id"}
        expected = 0
        for name, meta in key_audit.providers.CATALOG.items():
            if name == "gemini":
                continue
            slots = ("CLOUDFLARE_API_TOKEN",) if name == "cloudflare" else meta["env"]
            for index, slot in enumerate(slots):
                env[slot] = f"test-key-{name}-{index}"
                expected += len(meta["models"])
        calls = []
        def fake_call(provider, prompt, system, json_mode, model, api_key=None):
            calls.append((provider, model, api_key))
            return "OK"
        lines = []
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(key_audit.providers, "_call", side_effect=fake_call):
            self.assertTrue(key_audit.audit_text_providers(lines.append))
        self.assertEqual(len(calls), expected)
        self.assertTrue(all(key for _, _, key in calls))
        self.assertTrue(any("OPENAI_API_KEY_1" in line for line in lines))
        self.assertTrue(any("OPENAI_API_KEY_2" in line for line in lines))
        self.assertTrue(any("GROQ_API_KEY" in line for line in lines))

    def test_text_audit_fails_a_configured_key_when_no_model_works(self):
        env = {"GROQ_API_KEY": "groq-key", "CLOUDFLARE_ACCOUNT_ID": ""}
        lines = []
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(key_audit.providers, "_call", side_effect=key_audit.providers.ProviderError("groq", "auth", "bad key")):
            self.assertFalse(key_audit.audit_text_providers(lines.append))
        self.assertTrue(any("no model passed" in line for line in lines))

    def test_optional_text_provider_outage_does_not_block_healthy_gemini(self):
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch.object(key_audit, "audit_gemini", return_value=0), mock.patch.object(key_audit, "audit_text_providers", return_value=False), mock.patch("builtins.print") as output:
            self.assertEqual(key_audit.main(), 0)
        self.assertTrue(any("optional text-provider" in str(call) for call in output.call_args_list))

    def test_strict_all_text_provider_gate_can_be_enabled_explicitly(self):
        with mock.patch.dict("os.environ", {"NEXORA_REQUIRE_ALL_TEXT_PROVIDERS": "1"}, clear=True), mock.patch.object(key_audit, "audit_gemini", return_value=0), mock.patch.object(key_audit, "audit_text_providers", return_value=False), mock.patch("builtins.print"):
            self.assertEqual(key_audit.main(), 3)


    def test_config_only_audit_does_not_spend_provider_quota(self):
        env = {
            "GEMINI_API_KEY": "configured-gemini-key",
            "GROQ_API_KEY": "configured-groq-key",
        }
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(
            key_audit.requests, "post", side_effect=AssertionError("network request must not be sent")
        ):
            with mock.patch("builtins.print") as output:
                self.assertEqual(key_audit.main(["--config-only"]), 0)
        rendered = "\\n".join(str(call) for call in output.call_args_list)
        self.assertIn("no provider requests sent", rendered)
        self.assertIn("groq: configured", rendered)
        self.assertNotIn("configured-gemini-key", rendered)

    def test_config_only_audit_requires_gemini_but_never_calls_api(self):
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch.object(
            key_audit.requests, "post", side_effect=AssertionError("network request must not be sent")
        ), mock.patch("builtins.print"):
            self.assertEqual(key_audit.main(["--config-only"]), 2)


class OutputCheckTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def report(self, engine):
        p = self.dir / "r.json"
        p.write_text(json.dumps({"live_ai": True, "platform": "youtube", "voice": {"engine": engine}}), "utf-8")
        return p

    def test_mock_or_low_quality_tts_never_counts_as_real(self):
        for engine in ("mock-tone", "offline-espeak", "gtts", None):
            with self.assertRaisesRegex(AssertionError, "TTS not proven"):
                output_checks.check_live(self.report(engine), self.dir)

    def test_mock_analysis_never_counts_as_real(self):
        (self.dir / "video_analysis.json").write_text(json.dumps({"analysis_method": "mock (not AI-verified)", "frames": [{}] * 9}), "utf-8")
        with self.assertRaisesRegex(AssertionError, "not real Gemini"):
            output_checks.check_live(self.report("edge-tts"), self.dir)

    def test_srt_must_match_the_narrated_sentences(self):
        srt = self.dir / "a.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:05,000\nမင်္ဂလာ ပါ\n", "utf-8")
        output_checks.check_srt(srt, ["မင်္ဂလာပါ"], 5.0)
        with self.assertRaisesRegex(AssertionError, "differs"):
            output_checks.check_srt(srt, ["အခြားစာ"], 5.0)
