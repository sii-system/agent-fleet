import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "harbor_nightly_preflight", ROOT / ".github/scripts/harbor_nightly_preflight.py"
)
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)


class PreflightTest(unittest.TestCase):
    def response(self, data):
        return io.BytesIO(json.dumps(data).encode())

    def test_normalizes_the_same_gateway_forms_as_harbor(self):
        for path in ("", "/", "/v1", "/v1/", "/v1/chat/completions/"):
            self.assertEqual(preflight.api_root("https://gateway.invalid" + path),
                             "https://gateway.invalid/v1")

    def test_rejects_invalid_urls_without_echoing_credentials(self):
        for url in ("", "file:///tmp/model", "https://secret@gateway.invalid/v1",
                    "https://gateway.invalid/v1?key=secret"):
            with self.assertRaises(preflight.PreflightError) as error:
                preflight.api_root(url)
            self.assertNotIn("secret", str(error.exception))

    def test_checks_both_routes_for_claude_and_only_chat_for_opencode(self):
        for agent, routes in (("claude-code", ["chat/completions", "messages"]),
                              ("opencode", ["chat/completions"])):
            with (
                mock.patch.dict(os.environ, {"MODEL": "fake-model", "API_KEY": "fake-key",
                                             "BASE_URL_RAW": "https://gateway.invalid/v1"}),
                mock.patch.object(preflight, "probe") as probe,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(preflight.main(["--agent", agent]), 0)
                self.assertEqual([call.args[-1] for call in probe.call_args_list], routes)

    def test_sends_bounded_completions_with_the_selected_model_and_auth(self):
        for route in ("chat/completions", "messages"):
            response = {"type": "message"} if route == "messages" else {"choices": [{}]}
            with mock.patch.object(preflight, "urlopen", return_value=self.response(response)) as request:
                preflight.probe("https://gateway.invalid/v1", "fake-model", "fake-key", route)
                req = request.call_args.args[0]
                self.assertEqual(req.full_url, "https://gateway.invalid/v1/" + route)
                body = json.loads(req.data)
                self.assertEqual(body["model"], "fake-model")
                self.assertEqual(body["max_tokens"], 16)
                self.assertFalse(body["stream"])
                self.assertEqual(req.get_header("Authorization"), "Bearer fake-key")
                self.assertEqual(request.call_args.kwargs["timeout"], 20)
                if route == "messages":
                    self.assertEqual(req.get_header("X-api-key"), "fake-key")
                    self.assertEqual(req.get_header("Anthropic-version"), "2023-06-01")

    def test_permanent_errors_fail_immediately_without_leaking_server_body(self):
        for status in (400, 401, 403, 404):
            error = HTTPError("https://gateway.invalid", status, "secret", {}, io.BytesIO(b"secret"))
            with mock.patch.object(preflight, "urlopen", side_effect=error) as request:
                with self.assertRaisesRegex(preflight.PreflightError, f"HTTP {status}") as caught:
                    preflight.probe("https://gateway.invalid", "fake-model", "fake-key", "messages")
                self.assertEqual(request.call_count, 1)
                self.assertNotIn("secret", str(caught.exception))

    def test_transient_failures_recover_with_bounded_backoff(self):
        for error in (URLError("secret"), TimeoutError("secret"),
                      HTTPError("https://gateway.invalid", 429, "busy", {}, None),
                      HTTPError("https://gateway.invalid", 503, "down", {}, None)):
            with (
                mock.patch.object(preflight, "urlopen", side_effect=[error, self.response({"choices": [{}]})]) as request,
                mock.patch.object(preflight.time, "sleep") as sleep,
            ):
                preflight.probe("https://gateway.invalid", "fake-model", "fake-key", "chat/completions")
                self.assertEqual(request.call_count, 2)
                sleep.assert_called_once_with(1)

    def test_persistent_connection_failures_stop_after_three_attempts(self):
        with (
            mock.patch.object(preflight, "urlopen", side_effect=URLError("secret")) as request,
            mock.patch.object(preflight.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(preflight.PreflightError, "after 3 attempts"):
                preflight.probe("https://gateway.invalid", "fake-model", "fake-key", "messages")
            self.assertEqual(request.call_count, 3)
            self.assertEqual(sleep.call_args_list, [mock.call(1), mock.call(2)])

    def test_rejects_error_payloads_even_with_http_success(self):
        for data in ({"error": "secret"}, {}, [], None):
            with (
                mock.patch.object(preflight, "urlopen", return_value=self.response(data)),
                self.assertRaisesRegex(preflight.PreflightError, "invalid completion"),
            ):
                preflight.probe("https://gateway.invalid", "fake-model", "fake-key", "messages")

    def test_rejects_non_json_without_echoing_response(self):
        with (
            mock.patch.object(preflight, "urlopen", return_value=io.BytesIO(b"secret")),
            self.assertRaisesRegex(preflight.PreflightError, "not valid JSON"),
        ):
            preflight.probe("https://gateway.invalid", "fake-model", "fake-key", "messages")

    def test_missing_credentials_do_not_make_requests(self):
        with (
            mock.patch.dict(os.environ, {"MODEL": "fake-model", "API_KEY": ""}),
            mock.patch.object(preflight, "probe") as probe,
            contextlib.redirect_stderr(io.StringIO()) as output,
        ):
            self.assertEqual(preflight.main([]), 1)
            probe.assert_not_called()
            self.assertIn("::error::", output.getvalue())

    def configure(self, benchmark="sierra-research/tau3-bench", failure=None, **overrides):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "github-env"
            target.write_text("EXISTING=value\n")
            env = {
                "MODEL": "run-model", "API_KEY": "fake-run-key",
                "BASE_URL": "https://run.invalid/v1/chat/completions",
                "GITHUB_ENV": str(target), **overrides,
            }
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(preflight, "probe", side_effect=failure) as probe,
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as error,
            ):
                status = preflight.main(["--benchmark", benchmark])
            exported = dict(line.split("=", 1) for line in target.read_text().splitlines())
            return status, exported, probe.call_args_list, output.getvalue() + error.getvalue()

    def test_shared_run_configuration_is_forwarded_without_another_request(self):
        for benchmark, roles in (
            ("scale-ai/swe-atlas-qna", {"EVAL_MODEL": "run-model"}),
            ("sierra-research/tau3-bench", {
                "TAU2_USER_MODEL": "openai/run-model",
                "TAU2_NL_ASSERTIONS_MODEL": "openai/run-model",
                "TAU2_USER_LLM_ARGS_JSON": "{}",
            }),
        ):
            with self.subTest(benchmark=benchmark):
                status, exported, calls, log = self.configure(benchmark)
                self.assertEqual(status, 0, log)
                self.assertEqual(calls, [])
                self.assertEqual(exported, {
                    "EXISTING": "value", "OPENAI_BASE_URL": "https://run.invalid/v1",
                    "OPENAI_API_BASE": "https://run.invalid/v1",
                    "HARBOR_NIGHTLY_VERIFIER_SOURCE": "run", **roles,
                })
                self.assertNotIn("fake-run-key", log)

    def test_lab_probes_pinned_judge_and_exports_only_verifier_settings(self):
        for overrides, url, key in (
            ({}, "https://run.invalid/v1", "fake-run-key"),
            ({"ANTHROPIC_API_KEY": "fake-provider-key"}, "https://run.invalid/v1", "fake-run-key"),
            ({"ANTHROPIC_API_BASE": "https://RUN.INVALID:443/v1"}, "https://RUN.INVALID:443/v1", "fake-run-key"),
            ({"VERIFIER_BASE_URL_RAW": "https://judge.invalid/lab/v1/messages",
              "VERIFIER_API_KEY": "fake-judge-key"}, "https://judge.invalid/lab/v1", "fake-judge-key"),
            ({"ANTHROPIC_API_BASE": "https://role.invalid/v1/messages",
              "ANTHROPIC_API_KEY": "fake-role-key"}, "https://role.invalid/v1", "fake-role-key"),
        ):
            with self.subTest(url=url, overrides=overrides):
                status, env, calls, log = self.configure("harveyai/lab", **overrides)
                self.assertEqual(status, 0, log)
                self.assertEqual(calls, [mock.call(url, "claude-sonnet-4-6", key, "messages")])
                self.assertEqual(env, {
                    "EXISTING": "value", "HARBOR_LAB_JUDGE_URL": f"{url}/messages",
                    "HARBOR_LAB_JUDGE_API_KEY": key,
                })
                self.assertNotIn(key, log)

    def test_lab_unavailable_judge_leaves_environment_untouched(self):
        status, env, _, log = self.configure("harveyai/lab", preflight.PreflightError("HTTP 404"))
        self.assertEqual(status, 1)
        self.assertIn("LAB judge claude-sonnet-4-6: HTTP 404", log)
        self.assertEqual(env, {"EXISTING": "value"})

    def test_lab_requires_role_key_for_a_different_provider_origin(self):
        status, env, calls, _ = self.configure("harveyai/lab", ANTHROPIC_API_BASE="https://other.invalid")
        self.assertEqual(status, 1)
        self.assertEqual(calls, [])
        self.assertEqual(env, {"EXISTING": "value"})

    def test_only_distinct_role_models_are_probed(self):
        status, exported, calls, log = self.configure(
            TAU2_USER_MODEL="openai/other-model", TAU2_NL_ASSERTIONS_MODEL="other-model"
        )
        self.assertEqual(status, 0, log)
        self.assertEqual(calls, [mock.call(
            "https://run.invalid/v1", "other-model", "fake-run-key", "chat/completions"
        )])
        self.assertEqual(exported["TAU2_USER_MODEL"], "openai/other-model")
        self.assertEqual(exported["TAU2_NL_ASSERTIONS_MODEL"], "openai/other-model")

    def test_gateway_overrides_are_checked_by_normalized_endpoint_model_and_key(self):
        for url, key, needs_probe in (
            ("https://judge.invalid/v1", "fake-run-key", True),
            ("https://run.invalid/v1", "fake-judge-key", True),
            ("https://run.invalid/v1/chat/completions/", "fake-run-key", False),
        ):
            with self.subTest(url=url, key=key):
                status, exported, calls, log = self.configure(
                    VERIFIER_BASE_URL_RAW=url, VERIFIER_API_KEY=key
                )
                self.assertEqual(status, 0, log)
                root = preflight.api_root(url)
                self.assertEqual(calls, [mock.call(
                    root, "run-model", key, "chat/completions"
                )] if needs_probe else [])
                self.assertEqual(exported["OPENAI_BASE_URL"], root)
                self.assertEqual(exported["HARBOR_NIGHTLY_VERIFIER_SOURCE"], "override")
                self.assertNotIn("OPENAI_API_KEY", exported)
                self.assertNotIn(key, exported.values())
                self.assertNotIn(key, log)

    def test_failed_override_leaves_existing_environment_output_untouched(self):
        status, exported, calls, log = self.configure(
            failure=preflight.PreflightError("HTTP 404"),
            TAU2_NL_ASSERTIONS_MODEL="openai/unavailable-model",
        )
        self.assertEqual(status, 1)
        self.assertEqual(calls, [mock.call(
            "https://run.invalid/v1", "unavailable-model", "fake-run-key", "chat/completions"
        )])
        self.assertEqual(exported, {"EXISTING": "value"})
        self.assertIn("TAU2_NL_ASSERTIONS_MODEL", log)
        self.assertNotIn("fake-run-key", log)

    def test_invalid_configuration_is_rejected_before_requests_or_publication(self):
        for overrides in (
            {"MODEL": ""},
            {"API_KEY": "fake-key\nINJECTED=value"},
            {"TAU2_USER_MODEL": ""},
            {"TAU2_USER_MODEL": "model\nINJECTED=value"},
            {"VERIFIER_BASE_URL_RAW": "https://judge.invalid"},
            {"TAU2_USER_TEMPERATURE": "not-numeric"},
            {"TAU2_USER_TEMPERATURE": "nan"},
        ):
            with self.subTest(overrides=overrides):
                status, exported, calls, log = self.configure(**overrides)
                self.assertEqual(status, 1)
                self.assertEqual(calls, [])
                self.assertEqual(exported, {"EXISTING": "value"})
                self.assertNotIn("INJECTED", log)

    def test_explicit_tau_user_parameters_are_preserved(self):
        status, exported, calls, log = self.configure(
            TAU2_USER_REASONING_EFFORT="high", TAU2_USER_TEMPERATURE="0.2"
        )
        self.assertEqual(status, 0, log)
        self.assertEqual(calls, [])
        self.assertEqual(json.loads(exported["TAU2_USER_LLM_ARGS_JSON"]),
                         {"reasoning_effort": "high", "temperature": 0.2})
        explicit = '{"temperature":0.3}'
        status, exported, _calls, log = self.configure(TAU2_USER_LLM_ARGS_JSON=explicit)
        self.assertEqual(status, 0, log)
        self.assertEqual(exported.get("TAU2_USER_LLM_ARGS_JSON", explicit), explicit)

    def test_unrelated_benchmarks_need_no_role_configuration(self):
        status, exported, calls, log = self.configure("seta", MODEL="", API_KEY="")
        self.assertEqual(status, 0, log)
        self.assertEqual(calls, [])
        self.assertEqual(exported, {"EXISTING": "value"})

    def test_gpt5_override_uses_completion_token_budget(self):
        with mock.patch.object(preflight, "urlopen", return_value=self.response({"choices": [{}]})) as request:
            preflight.probe("https://judge.invalid/v1", "gpt-5.2", "fake-key", "chat/completions")
            body = json.loads(request.call_args.args[0].data)
            self.assertEqual(body["max_completion_tokens"], 16)
            self.assertNotIn("max_tokens", body)


if __name__ == "__main__":
    unittest.main()
