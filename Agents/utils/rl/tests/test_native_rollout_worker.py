"""Request isolation and bounded native rollout, using the installed Harbor API."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common" / "Harbor"))
from native_rollout_worker import (
    TrialConfig,
    build_default_trial_config,
    configure_trial,
    load_trial_template,
    serve,
)


class NativeRolloutTest(unittest.TestCase):
    def setUp(self):
        self.host = patch.dict(os.environ, RL_DATASET_NAME="swe", OPIK_PROJECT_NAME="test",
                               MODEL_REQUEST_CONFIG_JSON='{"version":1,"headers":{"set":{"X-Backend":"gpu:18081"}}}')
        self.host.start()
        self.addCleanup(self.host.stop)
        self.template = TrialConfig.model_validate({
            "task": {"path": "/tasks/original"},
            "agent": {"name": "claude-code", "model_name": "old", "kwargs": {"llm_kwargs": {"timeout": 900}},
                      "env": {"ANTHROPIC_AUTH_TOKEN": "unit-test-only", "CC_OPIK_ENABLE_HOOK": "false"}},
            "environment": {"import_path": "yicloud_opensandbox:YiCloudOpenSandboxEnvironment"},
        })

    def request(self, identity="one"):
        return {"request_id": identity, "request_file_id": identity, "task_id": identity,
                "task_path": "/tasks/" + identity, "session_id": "session-" + identity,
                "ray_submission_id": "ray", "dataset_name": "swe", "opik_project_name": "test",
                "model_name": identity, "api_base": "http://model-" + identity + "/v1",
                "environment_type": "opensandbox"}

    def test_launcher_starts_without_pythonpath_or_opik(self):
        script = Path(__file__).resolve().parents[1] / "run_rl_rollout_worker.sh"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent_bootstrap = root / "agent-bootstrap"
            agent_bootstrap.mkdir()
            marker = root / "agent-bootstrap-loaded"
            (agent_bootstrap / "sitecustomize.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
            )
            config = root / "config.json"
            config.write_text(self.template.model_dump_json())
            queue = root / "queue"
            (queue / "pending").mkdir(parents=True)
            # Exercise admission without creating a sandbox or calling a model.
            (queue / "pending/one.json").write_text(json.dumps(
                self.request() | {"environment_type": "docker"}
            ))
            result_file = queue / "results/one.json"
            # A clean child environment must not inherit CI's PYTHONPATH or site config.
            env = {
                "PATH": os.environ["PATH"], "HOME": str(root),
                "AGENT_FLEET_CONFIG_LOADED_ROOT": str(script.parents[3]),
                "ROLLOUT": "1", "HARBOR_NATIVE_CONCURRENCY": "1",
                "HARBOR_OPIK_PYTHON": sys.executable, "OPIK_URL": "",
                "RL_NATIVE_TRIAL_CONFIG": str(config), "RL_MAX_CONCURRENT": "2",
                "HARBOR_OPENSANDBOX_COMMAND_MODE": "async",
                "RL_QUEUE_DIR": str(queue), "JOBS_ROOT": str(root / "trials"),
                "OUTPUT_ROOT": str(root / "output"),
                "HARBOR_CLAUDE_CODE_DIR": str(agent_bootstrap),
            }
            worker = subprocess.Popen(
                ["bash", str(script), "1"], cwd=root, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            try:
                deadline = time.monotonic() + 15
                while not result_file.is_file() and worker.poll() is None:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                ready = result_file.is_file()
                if worker.poll() is None:
                    worker.terminate()
                output, _ = worker.communicate(timeout=10)
                self.assertTrue(ready, output)
                self.assertTrue(marker.is_file(), "native worker skipped the agent startup hooks")
                self.assertEqual(worker.returncode, 0, output)
                result = json.loads(result_file.read_text())
                self.assertFalse(result["ok"])
                self.assertEqual(result["exception_info"]["exception_type"], "ValueError")
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate()

    def test_native_launcher_preserves_transport_and_concurrency_and_rejects_invalid_mode(self):
        script = Path(__file__).resolve().parents[1] / "run_rl_rollout_worker.sh"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / "capture-python"
            executable.write_text(
                '#!/bin/sh\nprintf "%s|%s|%s|%s\\n" "$HARBOR_OPENSANDBOX_COMMAND_MODE" '
                '"$HARBOR_N_CONCURRENT" "$HARBOR_OPENSANDBOX_AUX_THREADS" "$HARBOR_OPENSANDBOX_PACKING_THREADS"\n'
            )
            executable.chmod(0o755)
            env = {"PATH": os.environ["PATH"], "HOME": str(root),
                   "AGENT_FLEET_CONFIG_LOADED_ROOT": str(script.parents[3]),
                   "ROLLOUT": "1", "HARBOR_NATIVE_CONCURRENCY": "1", "OPIK_URL": "",
                   "HARBOR_OPIK_PYTHON": str(executable), "RL_NATIVE_TRIAL_CONFIG": "prepared.json",
                   "RL_MAX_CONCURRENT": "128", "OUTPUT_ROOT": str(root / "output")}
            for mode, code in (("sync", 0), ("async", 0), ("invalid", 2)):
                settings = {"HARBOR_OPENSANDBOX_COMMAND_MODE": mode}
                if mode == "async":
                    settings.update(HARBOR_OPENSANDBOX_AUX_THREADS="7", HARBOR_OPENSANDBOX_PACKING_THREADS="2")
                result = subprocess.run(["bash", str(script), "1"], env=env | settings,
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                if code == 0:
                    self.assertEqual(result.stdout.strip(), f"{mode}|128|7|2" if mode == "async" else "sync|128||4")

    def test_fixed_phase_timeouts_ignore_task_defaults_and_global_multiplier(self):
        from types import SimpleNamespace

        from harbor.trial.trial import Trial
        from native_rollout_worker import RolloutTrialQueue
        from trial_timeouts import install_process_timeouts

        self.template.timeout_multiplier = 2
        for native in (False, True):
            for default in (360, 3000):
                options = {"build_timeout_sec": 1200, "agent_timeout_sec": 1800}
                config = configure_trial(self.template, self.request() | (options if native else {}), Path("/trials"))
                from harbor.trial.single_step import SingleStepTrial
                trial = object.__new__(SingleStepTrial)
                trial.config = config
                trial.task = SimpleNamespace(config=SimpleNamespace(
                    agent=SimpleNamespace(timeout_sec=default), verifier=SimpleNamespace(timeout_sec=500),
                    environment=SimpleNamespace(build_timeout_sec=default)))
                with patch.object(Trial, "_init_timeouts", Trial._init_timeouts):
                    if not native:
                        with patch.dict(os.environ, RL_TRIAL_AGENT_TIMEOUT_SEC="1800", RL_TRIAL_BUILD_TIMEOUT_SEC="1200"):
                            install_process_timeouts()
                    trial._init_timeouts()
                    if native:
                        RolloutTrialQueue(n_concurrent=1)._setup_hooks(trial)
                self.assertEqual((trial._environment_build_timeout_sec, trial._agent_timeout_sec), (1200, 1800))
                self.assertEqual(trial._verifier_timeout_sec, 1000)
        self.assertIsNone(self.template.agent.override_timeout_sec)

    def test_isolated_model_session_and_original_config(self):
        before = self.template.model_dump_json()
        first = configure_trial(self.template, self.request(), Path("/trials"))
        second = configure_trial(self.template, self.request("two"), Path("/trials"))
        self.assertEqual(first.agent.env["ANTHROPIC_BASE_URL"], "http://model-one")
        self.assertEqual(second.agent.env["ANTHROPIC_MODEL"], "two")
        self.assertIn("X-Session-Id: session-one", first.agent.env["ANTHROPIC_CUSTOM_HEADERS"])
        self.assertNotIn("session-two", first.agent.env["ANTHROPIC_CUSTOM_HEADERS"])
        self.assertEqual(first.agent.env["ANTHROPIC_AUTH_TOKEN"], "unit-test-only")
        self.assertEqual(self.template.model_dump_json(), before)
        self.assertEqual(first.job_id, second.job_id)

    def test_claude_session_defaults_respect_template_overrides(self):
        trial = configure_trial(self.template, self.request(), Path("/trials"))
        self.assertEqual(trial.agent.env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")
        self.assertEqual(trial.agent.env["CLAUDE_CODE_EXIT_AFTER_STOP_DELAY"], "3000")

        overrides = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0", "CLAUDE_CODE_EXIT_AFTER_STOP_DELAY": "9000"}
        self.template.agent.env.update(overrides)
        trial = configure_trial(self.template, self.request(), Path("/trials"))
        for key, value in overrides.items():
            self.assertEqual(trial.agent.env[key], value)

    def test_request_budgets_and_sampling(self):
        request = self.request() | {"max_turns": "64", "temperature": 0.7, "top_p": 0.9,
                                   "collect_rollout_details": "true", "force_build": "false",
                                   "llm_timeout": 100, "llm_max_retries": 0, "claude_code_max_output_tokens": 2048}
        config = configure_trial(self.template, request, Path("/trials"))
        self.assertEqual(config.agent.kwargs["max_turns"], 64)
        self.assertEqual(config.agent.kwargs["llm_kwargs"]["temperature"], 0.7)
        self.assertEqual(config.agent.env["API_TIMEOUT_MS"], "100000")
        self.assertIs(config.agent.kwargs["collect_rollout_details"], True)
        self.assertFalse(config.environment.force_build)

    def test_reject_incompatible_worker_identity(self):
        for change in ({"environment_type": "docker"}, {"environment_type": "runfield"},
                       {"dataset_name": "other"}, {"opik_project_name": "other"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                configure_trial(self.template, self.request() | change, Path("/trials"))

    def test_runfield_preserves_prepared_toolkits_and_uses_request_task(self):
        template = self.template.model_copy(deep=True)
        template.environment.import_path = "runfield_sandbox:RunfieldSandboxEnvironment"
        template.environment.kwargs = {"toolkits": ["registry.example/claude@" + "sha256:" + "a" * 64]}
        template.verifier.env = {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2"}
        request = self.request() | {"environment_type": "runfield"}
        config = configure_trial(template, request, Path("/trials"))
        self.assertEqual(config.task.path, Path("/tasks/one"))
        self.assertEqual(config.environment.kwargs, template.environment.kwargs)
        self.assertEqual(config.verifier.env, template.verifier.env)
        with self.assertRaisesRegex(ValueError, "matching the request backend"):
            configure_trial(template, self.request(), Path("/trials"))

    def test_refuses_unreconciled_active_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "active").mkdir()
            (root / "active/old.json").write_text("{}")
            with self.assertRaisesRegex(RuntimeError, "reconcile"):
                asyncio.run(serve(self.template, root, root / "trials", 2))

    def test_trial_failure_is_published_not_reported_as_reward_zero_success(self):
        async def exercise(root, missing_result):
            class Queue:
                def __init__(self, **kwargs):
                    pass

                async def submit(self, config):
                    if missing_result:
                        return
                    raise TimeoutError("unit-test trial failure")

            (root / "pending").mkdir()
            (root / "pending/one.json").write_text(json.dumps(self.request()))
            with patch("native_rollout_worker.RolloutTrialQueue", Queue):
                worker = asyncio.create_task(serve(self.template, root, root / "trials", 1))
                try:
                    output = root / "results/one.json"
                    for _ in range(100):
                        if output.exists():
                            break
                        await asyncio.sleep(0.02)
                    result = json.loads(output.read_text())
                    self.assertFalse(result["ok"])
                    self.assertIn("RuntimeError" if missing_result else "TimeoutError", json.dumps(result))
                    self.assertFalse((root / "active/one.json").exists())
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

        for missing_result in (False, True):
            with self.subTest(missing_result=missing_result), tempfile.TemporaryDirectory() as directory:
                asyncio.run(exercise(Path(directory), missing_result))

    def test_fifo_skips_requests_cancelled_during_sort_and_claim(self):
        from types import SimpleNamespace

        from rollout_remote_harbor import _wait_result

        async def exercise(root):
            pending = root / "pending"
            pending.mkdir()
            for identity in ("a", "b", "c"):
                (pending / f"{identity}.json").write_text(json.dumps(self.request(identity)))
            original_stat, original_rename = Path.stat, Path.rename

            def cancel_during_stat(path, *args, **kwargs):
                if path == pending / "a.json":
                    with self.assertRaises(TimeoutError):
                        _wait_result(root / "results/a.json", timeout=0)
                return original_stat(path, *args, **kwargs)

            def cancel_during_rename(path, target):
                if path == pending / "b.json":
                    with self.assertRaises(TimeoutError):
                        _wait_result(root / "results/b.json", timeout=0)
                return original_rename(path, target)

            async def submit(config):
                trial = config.trials_dir / config.trial_name
                trial.mkdir()
                (trial / "result.json").write_text("{}")
                return SimpleNamespace(exception_info=None, verifier_result=None)

            with (
                patch.object(Path, "stat", cancel_during_stat),
                patch.object(Path, "rename", cancel_during_rename),
                patch("native_rollout_worker.RolloutTrialQueue") as queue,
            ):
                queue.return_value.submit = submit
                worker = asyncio.create_task(serve(self.template, root, root / "trials", 1))
                try:
                    for _ in range(100):
                        if worker.done():
                            worker.result()
                        if not list(pending.glob("*.json")) and (root / "results/c.json").exists():
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(list((root / "results").glob("*.json")), [root / "results/c.json"])
                    self.assertTrue(json.loads((root / "results/c.json").read_text())["ok"])
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(exercise(Path(directory)))

    def test_queue_preserves_result_contract_and_bounds_admission(self):
        async def exercise(root):
            from types import SimpleNamespace
            running = peak = completed = 0
            admitted = []
            original_glob = Path.glob

            def newest_first(path, pattern):
                matches = original_glob(path, pattern)
                if path == root / "pending" and pattern == "*.json":
                    return iter(sorted(matches, reverse=True))
                return matches

            class Queue:
                def __init__(self, **kwargs):
                    self.limit = kwargs["n_concurrent"]
                    assert kwargs["retry_config"].max_retries == 0

                async def submit(self, config):
                    nonlocal running, peak, completed
                    admitted.append(config.trial_name)
                    running += 1
                    peak = max(peak, running)
                    await asyncio.sleep(0.02)
                    target = config.trials_dir / config.trial_name
                    target.mkdir(parents=True)
                    (target / "result.json").write_text(json.dumps({"agent_result": {}, "verifier_result": {"rewards": {"reward": 0}}}))
                    running -= 1
                    completed += 1
                    return SimpleNamespace(exception_info=None, verifier_result=SimpleNamespace(rewards={"reward": 0}))

            (root / "pending").mkdir()
            for index in range(5):
                path = root / "pending" / f"{index}.json"
                path.write_text(json.dumps(self.request(str(index))))
                timestamp = (index + 1) * 1_000_000_000
                os.utime(path, ns=(timestamp, timestamp))
            with patch("native_rollout_worker.RolloutTrialQueue", Queue), patch.object(Path, "glob", newest_first):
                worker = asyncio.create_task(serve(self.template, root, root / "trials", 2))
                try:
                    for _ in range(100):
                        if len(list((root / "results").glob("*.json"))) == 5:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(completed, 5)
                    self.assertEqual(admitted, [str(index) for index in range(5)])
                    self.assertEqual(peak, 2)
                    for path in (root / "results").glob("*.json"):
                        result = json.loads(path.read_text())
                        self.assertTrue(result["ok"])
                        self.assertEqual(result["reward"], 0)
                    self.assertEqual(list((root / "active").glob("*.json")), [])
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(exercise(Path(directory)))

    def test_build_default_trial_config_synthesizes_opensandbox_template(self):
        template = build_default_trial_config({
            "RL_AGENT": "claude-code",
            "RL_ENVIRONMENT_TYPE": "opensandbox",
            "RL_API_KEY": "xxx",
            "AGENT_FLEET_PROXY_AUTH_SECRET": "proxy-secret-123",
            "RL_DATASET_ROOT": "/datasets/seta",
            "RL_LLM_TIMEOUT": "600",
            "HARBOR_DISALLOWED_TOOLS": "WebSearch",
            "CLAUDE_CODE_VERSION": "2.1.90",
            "PIP_INDEX_URL": "https://pypi.org/simple/",
            "HARBOR_CC_NODE_DIST_URL": "https://mirror.example/node.tar.gz",
        })
        self.assertEqual(template.agent.name, "claude-code")
        self.assertEqual(template.environment.import_path, "yicloud_opensandbox:YiCloudOpenSandboxEnvironment")
        self.assertFalse(template.environment.mounts)
        self.assertEqual(template.agent.env["CC_NODE_DIST_URL"], "https://mirror.example/node.tar.gz")
        self.assertEqual(template.timeout_multiplier, 3.0)
        self.assertEqual(template.agent_setup_timeout_multiplier, 20.0)
        self.assertEqual(template.agent.env["ANTHROPIC_AUTH_TOKEN"], "proxy-secret-123")
        self.assertEqual(template.agent.env["CC_OPIK_ENABLE_HOOK"], "false")
        self.assertEqual(template.agent.env["CLAUDE_CODE_DISABLE_AUTOUPDATER"], "1")
        self.assertEqual(template.agent.env["PIP_INDEX_URL"], "https://pypi.org/simple/")
        self.assertEqual(template.verifier.env["PIP_INDEX_URL"], "https://pypi.org/simple/")
        self.assertEqual(template.agent.kwargs["version"], "2.1.90")
        self.assertEqual(template.agent.env["API_TIMEOUT_MS"], "600000")
        self.assertEqual(template.agent.env["CLAUDE_CODE_MAX_RETRIES"], "0")
        self.assertIn("WebSearch", template.agent.kwargs["disallowed_tools"])
        configured = configure_trial(template, self.request(), Path("/trials"))
        self.assertEqual(configured.agent.env["ANTHROPIC_AUTH_TOKEN"], "proxy-secret-123")
        self.assertEqual(configured.agent.env["ANTHROPIC_BASE_URL"], "http://model-one")

    def test_automatic_opensandbox_delivers_cached_claude_and_node(self):
        with tempfile.TemporaryDirectory() as directory:
            wheels = Path(directory) / "wheels"
            wheels.mkdir()
            (wheels / "node-runtime.tar.gz").touch()
            claude = Path(directory) / "claude.tgz"
            claude.touch()
            host = {
                "RL_ENVIRONMENT_TYPE": "opensandbox",
                "AGENT_FLEET_PROXY_AUTH_SECRET": "unit-test-only",
                "HARBOR_CC_CLAUDE_TGZ_SOURCE": str(claude),
                "HARBOR_CC_CLAUDE_TGZ_MOUNT_PATH": "/cache/claude.tgz",
                "HARBOR_CC_PY_WHEEL_DIR_SOURCE": str(wheels),
                "HARBOR_CC_PY_WHEEL_DIR_MOUNT_PATH": "/cache/wheels",
                "HARBOR_CC_NODE_DIST_URL": "https://mirror.example/node.tar.gz",
            }
            trial = configure_trial(load_trial_template(host), self.request(), Path("/trials"))
            self.assertEqual(trial.environment.mounts, [
                {"type": "bind", "source": str(claude), "target": trial.agent.env["CC_OPIK_CLAUDE_TGZ_PATH"],
                 "read_only": True},
                {"type": "bind", "source": str(wheels), "target": trial.agent.env["CC_OPIK_PY_WHEEL_DIR"],
                 "read_only": True},
            ])
            self.assertEqual(trial.agent.env["CC_NODE_DIST_URL"], host["HARBOR_CC_NODE_DIST_URL"])

            runfield = load_trial_template(host | {"RL_ENVIRONMENT_TYPE": "runfield"})
            self.assertFalse(runfield.environment.mounts)
            self.assertNotIn("CC_NODE_DIST_URL", runfield.agent.env)

    def test_automatic_opensandbox_activates_selected_verifier_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle.tar.gz"
            archive.touch()
            host = {
                "RL_ENVIRONMENT_TYPE": "opensandbox", "AGENT_FLEET_PROXY_AUTH_SECRET": "unit-test-only",
                "VERIFIER_RUNTIME_BUNDLE_ID": "bundle", "VERIFIER_RUNTIME_BUNDLE_ROOT": "/runtime/bundle",
                "VERIFIER_RUNTIME_BUNDLE_ARCHIVE_SOURCE": str(archive),
                "VERIFIER_RUNTIME_BUNDLE_ARCHIVE_MOUNT_PATH": "/cache/bundle.tar.gz",
                "HARBOR_VERIFIER_XDIST_WORKERS": "2",
            }
            trial = configure_trial(load_trial_template(host), self.request(), Path("/trials"))
            self.assertEqual(trial.environment.mounts, [
                {"type": "bind", "source": str(archive), "target": "/cache/bundle.tar.gz", "read_only": True},
            ])
            self.assertEqual(trial.verifier.env, {
                "HARBOR_VERIFIER_RUNTIME_BUNDLE_ID": "bundle",
                "HARBOR_VERIFIER_RUNTIME_BUNDLE_ROOT": "/runtime/bundle",
                "HARBOR_VERIFIER_RUNTIME_BUNDLE_ARCHIVE": "/cache/bundle.tar.gz",
                "HARBOR_VERIFIER_PYTHON": "/runtime/bundle/bin/python",
                "PYTEST_XDIST_AUTO_NUM_WORKERS": "2",
            })
            self.assertNotIn("HARBOR_VERIFIER_PYTHON", trial.agent.env)

    def test_automatic_opensandbox_delivers_web_mcp_only_when_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "web.pyz"
            host = {
                "RL_ENVIRONMENT_TYPE": "opensandbox", "AGENT_FLEET_PROXY_AUTH_SECRET": "unit-test-only",
                "HARBOR_CC_WEB_MCP_SOURCE": str(artifact), "HARBOR_CC_WEB_MCP_MOUNT_PATH": "/cache/web.pyz",
                "EXA_API_KEY": "test-search-key",
            }
            disabled = load_trial_template(host)
            self.assertFalse(disabled.environment.mounts)
            self.assertNotIn("EXA_API_KEY", disabled.agent.env)
            host["HARBOR_CC_WEB_MCP_ENABLED"] = "1"
            with self.assertRaisesRegex(ValueError, "HARBOR_CC_WEB_MCP"):
                load_trial_template(host)
            artifact.touch()
            trial = configure_trial(load_trial_template(host), self.request(), Path("/trials"))
            self.assertEqual(trial.environment.mounts, [
                {"type": "bind", "source": str(artifact), "target": "/cache/web.pyz", "read_only": True},
            ])
            self.assertEqual(trial.agent.env["CC_WEB_MCP_PATH"], "/cache/web.pyz")
            self.assertEqual(trial.agent.env["EXA_API_KEY"], "test-search-key")
            self.assertNotIn("EXA_API_KEY", trial.verifier.env)

    def test_build_default_trial_config_supports_runfield(self):
        template = build_default_trial_config({
            "RL_AGENT": "claude-code",
            "RL_ENVIRONMENT_TYPE": "runfield",
            "AGENT_FLEET_PROXY_AUTH_SECRET": "proxy-secret-rf",
            "HARBOR_VERIFIER_XDIST_WORKERS": "2",
            "RL_MAX_TURNS": "128",
            "RL_ENABLE_SUMMARIZE": "false",
        })
        self.assertEqual(template.environment.import_path, "runfield_sandbox:RunfieldSandboxEnvironment")
        configured = configure_trial(template, self.request() | {"environment_type": "runfield"}, Path("/trials"))
        self.assertEqual(configured.environment.import_path, "runfield_sandbox:RunfieldSandboxEnvironment")
        self.assertEqual(configured.verifier.env["PYTEST_XDIST_AUTO_NUM_WORKERS"], "2")
        self.assertEqual(configured.agent.kwargs["max_turns"], 128)
        self.assertFalse(configured.agent.kwargs["enable_summarize"])

    def test_benchmark_key_does_not_authorize_rollouts(self):
        with self.assertRaisesRegex(ValueError, "AGENT_FLEET_PROXY_AUTH_SECRET"):
            load_trial_template({"RL_ENVIRONMENT_TYPE": "runfield", "API_KEY": "benchmark-only"})

    def test_build_default_trial_config_rejects_unsupported_agent_or_env(self):
        for env in (
            {"RL_AGENT": "opencode", "RL_ENVIRONMENT_TYPE": "opensandbox"},
            {"RL_AGENT": "claude-code", "RL_ENVIRONMENT_TYPE": "docker"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                build_default_trial_config(env)

    def test_load_trial_template_prefers_explicit_file_and_falls_back_to_default(self):
        auto = load_trial_template({"AGENT_FLEET_PROXY_AUTH_SECRET": "auto-secret", "RL_ENVIRONMENT_TYPE": "runfield"})
        self.assertEqual(auto.agent.env["ANTHROPIC_AUTH_TOKEN"], "auto-secret")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "custom.json"
            config.write_text(self.template.model_dump_json(context={"redact_sensitive_env": False}))
            loaded = load_trial_template({"RL_NATIVE_TRIAL_CONFIG": str(config)})
            self.assertEqual(loaded.agent.env["ANTHROPIC_AUTH_TOKEN"], "unit-test-only")


if __name__ == "__main__":
    unittest.main()
