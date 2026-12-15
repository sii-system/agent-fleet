from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HARBOR_DIR = Path(__file__).resolve().parents[1]


class HarborEnvAliasTests(unittest.TestCase):
    def load_env(self, **overrides: str) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    (
                        'source "$1"; source "$1"; python3 -c '
                        "'import json, os; print(json.dumps(dict(os.environ)))'"
                    ),
                    "bash",
                    str(HARBOR_DIR / "env.sh"),
                ],
                env={
                    "PATH": os.environ["PATH"],
                    "HOME": tmp,
                    "AGENT_FLEET_CONFIG_LOADED_ROOT": str(HARBOR_DIR.parents[3]),
                    "AGENT_FLEET_PATHS_FILE": f"{tmp}/missing.env",
                    "AGENT_FLEET_RUNTIME_DIR": f"{tmp}/runtime",
                    "OPIK_URL": "",
                    **overrides,
                },
                capture_output=True,
                text=True,
                check=True,
            )
        return json.loads(result.stdout)

    def test_defaults_export_only_canonical_run_settings(self) -> None:
        env = self.load_env()
        self.assertEqual(env["HARBOR_N_ATTEMPTS"], "1")
        self.assertEqual(env["HARBOR_MAX_RETRIES"], "2")
        self.assertEqual(env["HARBOR_INCLUDE_TASKS"], "")
        for old in ("N_ATTEMPTS", "HARBOR_RUNS", "MAX_RETRIES", "INCLUDE_TASKS"):
            self.assertNotIn(old, env)

    def test_native_opensandbox_exports_selected_runtime_inputs(self) -> None:
        settings = {"ROLLOUT": "1", "HARBOR_NATIVE_CONCURRENCY": "1", "RL_ENVIRONMENT_TYPE": "opensandbox"}
        env = self.load_env(**settings, RL_DATASET_NAME="agent-fleet-swe-rebench-v2")
        bundle = "agent-fleet-swe-rebench-v2-verifier-bundle"
        self.assertEqual(env["VERIFIER_RUNTIME_BUNDLE_ID"], bundle)
        self.assertTrue(env["VERIFIER_RUNTIME_BUNDLE_ARCHIVE_SOURCE"].endswith(f"/{bundle}.tar.gz"))
        self.assertTrue(env["VERIFIER_RUNTIME_BUNDLE_ARCHIVE_MOUNT_PATH"].endswith(f"/{bundle}.tar.gz"))
        self.assertTrue(env["VERIFIER_RUNTIME_BUNDLE_ROOT"].endswith(f"/{bundle}"))
        web = self.load_env(**settings, RL_DATASET_NAME="browsecomp", HARBOR_CC_WEB_MCP_ENABLED="1")
        self.assertEqual(web["EXA_API_KEY"], "anonymous")
        self.assertEqual(web["VERIFIER_RUNTIME_BUNDLE_ID"], "none")

    def test_provider_credentials_use_shared_gateway_for_all_agents(self) -> None:
        # Agent choice and URL normalization are independent; cover each once.
        cases = [(agent, "") for agent in
                 ("claude-code", "opencode", "pi", "dsh-sdk-minimal", "oracle")]
        cases += [("claude-code", suffix) for suffix in
                  ("/", "/v1", "/v1/", "/v1/chat/completions/")]
        expected = {
            "OPENAI_API_KEY": "fake-shared-key",
            "ANTHROPIC_API_KEY": "fake-shared-key",
            "OPENAI_BASE_URL": "https://gateway.invalid/v1",
            "OPENAI_API_BASE": "https://gateway.invalid/v1",
            "ANTHROPIC_BASE_URL": "https://gateway.invalid",
            "BASE_URL": "https://gateway.invalid",
        }
        for agent, suffix in cases:
            with self.subTest(agent=agent, suffix=suffix):
                env = self.load_env(
                    AGENT=agent, BASE_URL="https://gateway.invalid" + suffix,
                    API_KEY="fake-shared-key",
                )
                self.assertEqual({key: env[key] for key in expected}, expected)

    def test_explicit_provider_credentials_including_empty_values_win(self) -> None:
        for value in ("provider-override", ""):
            with self.subTest(value=value):
                overrides = dict.fromkeys(
                    (
                        "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
                        "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                    ),
                    value,
                )
                env = self.load_env(
                    BASE_URL="https://gateway.invalid/v1",
                    API_KEY="fake-shared-key",
                    **overrides,
                )
                for name in overrides:
                    self.assertEqual(env[name], value)

    def test_empty_shared_settings_do_not_create_provider_credentials(self) -> None:
        env = self.load_env(BASE_URL="", API_KEY="")
        for name in (
            "API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
            "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
        ):
            self.assertEqual(env[name], "")

    def test_rollout_does_not_inherit_fixed_benchmark_provider_defaults(self) -> None:
        env = self.load_env(
            ROLLOUT="1", BASE_URL="https://listener.invalid", API_KEY="fake-listener-key"
        )
        for name in (
            "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
            "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
        ):
            self.assertNotIn(name, env)
        for value in ("https://explicit-provider.invalid", ""):
            env = self.load_env(
                ROLLOUT="1", BASE_URL="https://listener.invalid",
                ANTHROPIC_BASE_URL=value,
                OPENAI_API_BASE=value,
            )
            self.assertEqual(env["ANTHROPIC_BASE_URL"], value)
            self.assertEqual(env["OPENAI_API_BASE"], value)

    def test_summary_and_analyzer_have_independent_opt_in_defaults(self) -> None:
        env = self.load_env()
        self.assertEqual(env["HARBOR_SUMMARY_ENABLED"], "1")
        self.assertEqual(env["HARBOR_ANALYZER_ENABLED"], "0")
        env = self.load_env(HARBOR_MONITOR_ENABLED="0", HARBOR_SUMMARY_ENABLED="0")
        self.assertEqual(env["HARBOR_SUMMARY_ENABLED"], "0")
        self.assertEqual(env["HARBOR_ANALYZER_ENABLED"], "0")
        env = self.load_env(HARBOR_ANALYZER_ENABLED="1")
        self.assertEqual(env["HARBOR_ANALYZER_ENABLED"], "1")
        self.assertEqual(env["HARBOR_SUMMARY_ENABLED"], "1")

    def test_summary_uses_shared_gateway_not_agent_proxy_credentials(self) -> None:
        overrides = {"API_KEY": "shared-key", "BASE_URL": "https://gateway.invalid/v1",
                     "ANTHROPIC_AUTH_TOKEN": "agent-placeholder",
                     "ANTHROPIC_BASE_URL": "https://agent-proxy.invalid"}
        env = self.load_env(**overrides)
        self.assertEqual(env["HARBOR_ANALYZER_API_KEY"], "shared-key")
        self.assertEqual(env["HARBOR_ANALYZER_BASE_URL"], "https://gateway.invalid/v1")
        env = self.load_env(**overrides, HARBOR_ANALYZER_API_KEY="summary-key",
                            HARBOR_ANALYZER_BASE_URL="https://summary.invalid/v1")
        self.assertEqual(env["HARBOR_ANALYZER_API_KEY"], "summary-key")
        self.assertEqual(env["HARBOR_ANALYZER_BASE_URL"], "https://summary.invalid/v1")

    def test_custom_rollout_declarations_survive_sourcing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollout_env = Path(tmp) / "rollout.env"
            rollout_env.write_text(
                "declare -x RL_PORT=19999\ndeclare -x RL_ENVIRONMENT_TYPE=qz\n"
            )
            env = self.load_env(ROLLOUT="1", RL_ENV_FILE=str(rollout_env))
        self.assertEqual(env["RL_PORT"], "19999")
        self.assertEqual(env["RL_ENVIRONMENT_TYPE"], "qz")
        self.assertEqual(env["HARBOR_ENVIRONMENT_TYPE"], "qz")

    def test_web_mcp_rejects_managed_backends_with_cold_or_warm_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for cached in (False, True):
                if cached:
                    subprocess.run(
                        ["python3", str(HARBOR_DIR.parent / "mcp/build.py"), tmp],
                        check=True,
                        capture_output=True,
                    )
                for backend in ("e2b", "qz"):
                    for setting in ("HARBOR_ENVIRONMENT_TYPE", "RL_ENVIRONMENT_TYPE"):
                        with self.subTest(cached=cached, backend=backend, setting=setting):
                            with self.assertRaises(subprocess.CalledProcessError) as error:
                                self.load_env(
                                    HARBOR_CC_WEB_MCP_ENABLED="1",
                                    LOCAL_WHEEL_DIR=tmp,
                                    **{setting: backend},
                                )
                            self.assertIn(
                                f"Web MCP is not supported on {backend}",
                                error.exception.stderr,
                            )

    def test_web_mcp_backend_guard_preserves_supported_and_disabled_modes(self) -> None:
        for backend in ("docker", "opensandbox", "e2b", "qz"):
            modes = ("0", "1") if backend in ("docker", "opensandbox") else ("0",)
            for enabled in modes:
                with self.subTest(backend=backend, enabled=enabled):
                    env = self.load_env(
                        HARBOR_ENVIRONMENT_TYPE=backend,
                        HARBOR_CC_WEB_MCP_ENABLED=enabled,
                        HARBOR_CC_WEB_MCP_SOURCE="/ignored/stale-mcp.pyz",
                    )
                    self.assertEqual(bool(env["HARBOR_CC_WEB_MCP_SOURCE"]), enabled == "1")

    def test_web_mcp_guard_checks_backend_from_custom_rollout_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rollout_env = Path(tmp) / "rollout.env"
            rollout_env.write_text("declare -x RL_ENVIRONMENT_TYPE=qz\n")
            with self.assertRaises(subprocess.CalledProcessError) as error:
                self.load_env(
                    ROLLOUT="1", RL_ENV_FILE=str(rollout_env), HARBOR_CC_WEB_MCP_ENABLED="1"
                )
            self.assertIn("Web MCP is not supported on qz", error.exception.stderr)

    def test_legacy_inputs_resolve_to_canonical_settings(self) -> None:
        for old, new, value in (
            ("N_ATTEMPTS", "HARBOR_N_ATTEMPTS", "3"),
            ("HARBOR_RUNS", "HARBOR_N_ATTEMPTS", "4"),
            ("MAX_RETRIES", "HARBOR_MAX_RETRIES", "0"),
            ("INCLUDE_TASKS", "HARBOR_INCLUDE_TASKS", "task-a,task-b"),
        ):
            with self.subTest(alias=old):
                self.assertEqual(self.load_env(**{old: value})[new], value)

    def test_canonical_inputs_win_over_conflicting_aliases(self) -> None:
        env = self.load_env(
            HARBOR_N_ATTEMPTS="2",
            N_ATTEMPTS="3",
            HARBOR_RUNS="4",
            HARBOR_MAX_RETRIES="0",
            MAX_RETRIES="5",
            HARBOR_INCLUDE_TASKS="task-a",
            INCLUDE_TASKS="task-b",
        )
        self.assertEqual(env["HARBOR_N_ATTEMPTS"], "2")
        self.assertEqual(env["HARBOR_MAX_RETRIES"], "0")
        self.assertEqual(env["HARBOR_INCLUDE_TASKS"], "task-a")

    def test_explicit_empty_canonical_filter_blocks_legacy_filter(self) -> None:
        env = self.load_env(HARBOR_INCLUDE_TASKS="", INCLUDE_TASKS="stale-task")
        self.assertEqual(env["HARBOR_INCLUDE_TASKS"], "")

    def test_empty_numeric_inputs_use_aliases_or_defaults(self) -> None:
        for aliases, expected in (
            ({}, ("1", "2")),
            ({"N_ATTEMPTS": "3", "MAX_RETRIES": "0"}, ("3", "0")),
            ({"N_ATTEMPTS": "3", "HARBOR_RUNS": "4"}, ("4", "2")),
        ):
            with self.subTest(aliases=aliases):
                env = self.load_env(
                    HARBOR_N_ATTEMPTS="", HARBOR_MAX_RETRIES="", **aliases
                )
                self.assertEqual(
                    (env["HARBOR_N_ATTEMPTS"], env["HARBOR_MAX_RETRIES"]), expected
                )

    def test_harbor_runs_wins_when_both_legacy_attempt_names_are_set(self) -> None:
        env = self.load_env(N_ATTEMPTS="3", HARBOR_RUNS="4")
        self.assertEqual(env["HARBOR_N_ATTEMPTS"], "4")

    def test_opik_endpoints_follow_url_despite_stale_derived_values(self) -> None:
        for url, base in (
            ("https://opik.example/api", "https://opik.example"),
            ("https://opik.example/api/", "https://opik.example"),
            ("https://opik.example", "https://opik.example"),
            ("", ""),
        ):
            with self.subTest(url=url):
                env = self.load_env(
                    OPIK_URL=url,
                    OPIK_URL_OVERRIDE="https://stale.example/api",
                    OPIK_BASE="https://stale.example",
                )
                self.assertEqual(env["OPIK_URL_OVERRIDE"], url)
                self.assertEqual(env["OPIK_BASE"], base)

    def test_queue_worker_preserves_attempts_and_retries_in_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.load_env(
                AGENT="opencode", OUTPUT_PATH=tmp, DATASET_NAME="auto",
                DATASET_PATH=tmp, LOCAL_WHEEL_DIR=f"{tmp}/missing-cache",
                HARBOR_ENVIRONMENT_TYPE="e2b", HARBOR_DRY_RUN="1",
                HARBOR_N_ATTEMPTS="2", HARBOR_MAX_RETRIES="0",
            )
            # Supply a ready queue and exercise the actual worker entrypoint.
            for key, contents in (("TASK_FILE", "task-a\n"), ("WORKERS_READY_FILE", "")):
                path = Path(env[key])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
            result = subprocess.run(
                ["bash", str(HARBOR_DIR / "run_harbor_worker.sh"), "1"],
                env={**env, "HOME": tmp}, capture_output=True, text=True,
                check=True, timeout=10,
            )
            commands = self.opencode_commands(result.stdout)
            self.assertEqual(len(commands), 2)
            for command in commands:
                for option, value in (("-k", "1"), ("--max-retries", "0"), ("-i", "task-a")):
                    self.assertEqual(command[command.index(option) + 1], value)
            self.assertIn("task-a", (Path(env["QUEUE_DIR"]) / "done.txt").read_text())

    @staticmethod
    def opencode_commands(output):
        commands = []
        for section in output.split("[INFO] attempt ")[1:]:
            # Dry-run emits one argv token per indented line.
            commands.append([line.strip() for line in section.splitlines() if line[:1].isspace()])
        return commands

    def test_opencode_runs_each_attempt_once_for_local_and_registry_datasets(
        self,
    ) -> None:
        for dataset in ("auto", "terminalbench21"):
            with self.subTest(dataset=dataset), tempfile.TemporaryDirectory() as tmp:
                for relative in (
                    "dataset",
                    "run/runtime/opencode",
                    "run/queue/opencode",
                ):
                    (Path(tmp) / relative).mkdir(parents=True)
                env = self.load_env(
                    AGENT="opencode",
                    DATASET_NAME=dataset,
                    DATASET_PATH=f"{tmp}/dataset",
                    OUTPUT_PATH=f"{tmp}/run",
                    HARBOR_ENVIRONMENT_TYPE="e2b",
                    HARBOR_DRY_RUN="1",
                    HARBOR_N_ATTEMPTS="3",
                    HARBOR_MAX_RETRIES="0",
                    HARBOR_INCLUDE_TASKS="fix-git",
                )
                result = subprocess.run(
                    ["bash", str(HARBOR_DIR / "harboropik.sh")],
                    env={**env, "HOME": tmp},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(result.stdout.count("[INFO] attempt "), 3)
                commands = self.opencode_commands(result.stdout)
                self.assertEqual([command[command.index("-k") + 1] for command in commands], ["1"] * 3)
                self.assertIn("attempt 3/3 trial_id=attempt-3", result.stdout)
                task = (
                    "terminal-bench/fix-git"
                    if dataset == "terminalbench21"
                    else "fix-git"
                )
                self.assertEqual([command[command.index("-i") + 1] for command in commands], [task] * 3)


if __name__ == "__main__":
    unittest.main()
