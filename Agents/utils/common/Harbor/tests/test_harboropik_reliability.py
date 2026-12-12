from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HARBOR_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = HARBOR_DIR.parents[3]
HARBOROPIK = HARBOR_DIR / "harboropik.sh"


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _parse_opencode_dry_run_commands(stdout: str) -> list[list[str]]:
    commands: list[list[str]] = []
    current: list[str] | None = None
    for line in stdout.splitlines():
        if line.startswith("[INFO] harbor cmd: "):
            if current is not None:
                commands.append(current)
            current = []
            continue
        if current is not None:
            if line.startswith("  "):
                current.append(line[2:])
            else:
                commands.append(current)
                current = None
    if current is not None:
        commands.append(current)
    return commands


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [
        argv[idx + 1]
        for idx in range(len(argv) - 1)
        if argv[idx] == flag
    ]


class HarboropikReliabilityTest(unittest.TestCase):
    def _prepare_fixture(
        self,
        root: Path,
        *,
        task_image_cli: Path | None = None,
    ) -> dict[str, str]:
        tools = root / "bin"
        tools.mkdir(parents=True, exist_ok=True)
        for tool_name in ("uv", "uvx", "curl"):
            _write_executable(tools / tool_name, "#!/usr/bin/env bash\nexit 0\n")
        _write_executable(
            tools / "file",
            '#!/usr/bin/env bash\necho "ELF 64-bit executable"\n',
        )
        _write_executable(
            tools / "uname",
            "#!/usr/bin/env bash\necho Linux\n",
        )

        dataset = root / "dataset"
        task_dir = dataset / "0"
        (task_dir / "environment").mkdir(parents=True, exist_ok=True)
        (task_dir / "task.toml").write_text(
            "[environment]\nbuild_timeout_sec = 60\n",
            encoding="utf-8",
        )
        (task_dir / "environment" / "Dockerfile").write_text(
            "FROM ubuntu:24.04\n",
            encoding="utf-8",
        )

        selected = root / "selected.txt"
        selected.write_text("0\n", encoding="utf-8")

        home = root / "home"
        home.mkdir(exist_ok=True)
        output_path = root / "output"
        runtime_dir = output_path / "runtime"
        queue_dir = output_path / "queue"
        jobs_root = output_path / "jobs"
        for directory in (runtime_dir, queue_dir, jobs_root):
            directory.mkdir(parents=True, exist_ok=True)

        env = {
            "PATH": f"{tools}:{os.environ['PATH']}",
            "HOME": str(home),
            "AGENT_FLEET_CONFIG_LOADED_ROOT": str(REPO_ROOT),
            "AGENT_FLEET_PATHS_FILE": str(root / "absent-paths"),
            "AGENT": "opencode",
            "DATASET_NAME": "auto",
            "DATASET_PATH": str(dataset),
            "TASK_SOURCE_FILE": str(selected),
            "RUN_ID": "harboropik-reliability-test",
            "OUTPUT_PATH": str(output_path),
            "QUEUE_DIR": str(queue_dir),
            "RUNTIME_DIR": str(runtime_dir),
            "JOBS_ROOT": str(jobs_root),
            "HARBOR_DRY_RUN": "1",
            "HARBOR_ENVIRONMENT_TYPE": "docker",
            "HARBOR_N_ATTEMPTS": "1",
            "HARBOR_N_CONCURRENT": "1",
            "HARBOR_MAX_RETRIES": "1",
            "HARBOR_RUNNER_PREPARE": "0",
            "HARBOR_OPIK_PYTHON": sys.executable,
            "HARBOR_CC_PY_WHEEL_DIR_SOURCE": "",
            "OPIK_URL": "",
            "API_KEY": "fake-api-key",
            "BASE_URL": "https://model.example",
            "MODEL": "test-model",
            "ROLLOUT": "0",
            "HARBOR_QUEUE_WORKER": "0",
            "HARBOR_FIXER_VERIFICATION_RERUN": "0",
            "HARBOR_ONLINE_ANALYSIS": "0",
        }
        if task_image_cli is not None:
            env["HARBOR_TASK_IMAGE_CLI"] = str(task_image_cli)
        return env

    def test_native_registry_exit_trap_cleans_up_verifier_uv_bin_dir(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            env = self._prepare_fixture(root)
            env.update(
                {
                    "HARBOR_NATIVE_CONCURRENCY": "1",
                    "HARBOR_INCLUDE_TASKS": "",
                }
            )
            result = subprocess.run(
                ["bash", str(HARBOROPIK)],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            runtime_dir = Path(env["RUNTIME_DIR"])
            exit_file = runtime_dir / "harbor-benchmark.exit"
            self.assertTrue(
                exit_file.is_file(),
                "expected record_harbor_benchmark_exit EXIT trap to run",
            )
            self.assertEqual(exit_file.read_text(encoding="utf-8").strip(), "0")

            commands = _parse_opencode_dry_run_commands(result.stdout)
            self.assertEqual(len(commands), 1, result.stdout)
            mounts_values = _flag_values(commands[0], "--mounts-json")
            self.assertEqual(len(mounts_values), 1, commands[0])
            mounts = json.loads(mounts_values[0])
            uv_sources = [
                Path(entry["source"])
                for entry in mounts
                if "verifier-uv." in entry.get("source", "")
            ]
            self.assertEqual(len(uv_sources), 1, mounts)
            self.assertFalse(
                uv_sources[0].exists(),
                f"verifier uv temp dir leaked after EXIT trap: {uv_sources[0]}",
            )
            self.assertEqual(list(runtime_dir.glob("verifier-uv.*")), [])

    def test_opencode_dry_run_forwards_limit_force_build_and_retry_flags(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            base_env = self._prepare_fixture(root)
            configured_env = base_env | {
                "HARBOR_INCLUDE_TASKS": "0",
                "HARBOR_LIMIT": "3",
                "HARBOR_FORCE_BUILD": "true",
                "HARBOR_RETRY_INCLUDE_EXCEPTIONS": " TimeoutError , ConnectionError , ",
                "HARBOR_RETRY_EXCLUDE_EXCEPTIONS": (
                    " RewardFileNotFoundError , VerifierOutputParseError "
                ),
            }
            configured = subprocess.run(
                ["bash", str(HARBOROPIK)],
                env=configured_env,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(
                configured.returncode, 0, configured.stdout + configured.stderr
            )
            commands = _parse_opencode_dry_run_commands(configured.stdout)
            self.assertEqual(len(commands), 1, configured.stdout)
            argv = commands[0]
            self.assertEqual(_flag_values(argv, "-l"), ["3"])
            self.assertIn("--force-build", argv)
            self.assertEqual(
                _flag_values(argv, "--retry-include"),
                ["TimeoutError", "ConnectionError"],
            )
            self.assertEqual(
                _flag_values(argv, "--retry-exclude"),
                ["RewardFileNotFoundError", "VerifierOutputParseError"],
            )

            force_one = subprocess.run(
                ["bash", str(HARBOROPIK)],
                env=base_env | {"HARBOR_INCLUDE_TASKS": "0", "HARBOR_FORCE_BUILD": "1"},
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(
                force_one.returncode, 0, force_one.stdout + force_one.stderr
            )
            self.assertIn("--force-build", _parse_opencode_dry_run_commands(force_one.stdout)[0])

            unset = subprocess.run(
                ["bash", str(HARBOROPIK)],
                env=base_env
                | {
                    "HARBOR_INCLUDE_TASKS": "0",
                    "HARBOR_LIMIT": "",
                    "HARBOR_FORCE_BUILD": "0",
                    "HARBOR_RETRY_INCLUDE_EXCEPTIONS": "",
                    "HARBOR_RETRY_EXCLUDE_EXCEPTIONS": "",
                },
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(unset.returncode, 0, unset.stdout + unset.stderr)
            unset_argv = _parse_opencode_dry_run_commands(unset.stdout)[0]
            self.assertEqual(_flag_values(unset_argv, "-l"), [])
            self.assertNotIn("--force-build", unset_argv)
            self.assertEqual(_flag_values(unset_argv, "--retry-include"), [])
            self.assertEqual(_flag_values(unset_argv, "--retry-exclude"), [])

    def test_opencode_prepares_opensandbox_image_once_across_multiple_attempts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            calls_log = root / "image_manager_calls.log"
            expected_image_ref = (
                "harbor.example.internal/test-project/task-0"
                "@sha256:" + ("a" * 64)
            )
            fake_manager = root / "fake_image_manager.py"
            fake_manager.write_text(
                "\n".join(
                    [
                        "import json",
                        "import sys",
                        "from pathlib import Path",
                        f"calls_log = Path({str(calls_log)!r})",
                        "with calls_log.open('a', encoding='utf-8') as handle:",
                        "    handle.write('call\\n')",
                        "args = sys.argv[1:]",
                        "bundle_path = Path(args[args.index('--bundle-manifest-output') + 1])",
                        "bundle_path.parent.mkdir(parents=True, exist_ok=True)",
                        "bundle = {",
                        "    'schema_version': 2,",
                        "    'main': 'main',",
                        "    'services': {",
                        "        'main': {",
                        f"            'image': {{'digest_ref': {expected_image_ref!r}}},",
                        "        }",
                        "    },",
                        "}",
                        "bundle_path.write_text(json.dumps(bundle), encoding='utf-8')",
                        f"print({expected_image_ref!r})",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            env = self._prepare_fixture(root, task_image_cli=fake_manager)
            env.update(
                {
                    "HARBOR_ENVIRONMENT_TYPE": "opensandbox",
                    "HARBOR_N_ATTEMPTS": "2",
                    "HARBOR_INCLUDE_TASKS": "0",
                    "YICLOUD_HARBOR_HOST": "harbor.example.internal",
                    "YICLOUD_HARBOR_PROJECT": "test-project",
                    "YICLOUD_PUBLIC_KEY": "fake-public",
                    "YICLOUD_SECRET_KEY": "fake-secret",
                    "YICLOUD_PROJECT_NAME": "test-project",
                    "YICLOUD_SANDBOX_ENVIRONMENT_ID": "env-test",
                    "YICLOUD_SANDBOX_ENVIRONMENT_NAME": "test-environment",
                }
            )
            result = subprocess.run(
                ["bash", str(HARBOROPIK)],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            self.assertTrue(calls_log.is_file(), result.stderr)
            self.assertEqual(
                calls_log.read_text(encoding="utf-8").splitlines(),
                ["call"],
                "expected task image manager to run once across HARBOR_N_ATTEMPTS=2",
            )
            self.assertEqual(
                result.stderr.count("preparing Harbor task image for task: 0"),
                1,
                result.stderr,
            )
            self.assertNotIn(
                "using OpenSandbox Bundle Manifest:",
                result.stderr,
                "prepare_opensandbox_image_ref should not re-run inside attempt loop",
            )

            commands = _parse_opencode_dry_run_commands(result.stdout)
            self.assertEqual(len(commands), 2, result.stdout)
            for attempt_idx, argv in enumerate(commands, start=1):
                self.assertIn(f"HARBOR_TRIAL_ID=attempt-{attempt_idx}", argv)
                ek_values = _flag_values(argv, "--ek")
                self.assertIn(f"image_ref={expected_image_ref}", ek_values)
                self.assertTrue(
                    any(
                        value.startswith("bundle_manifest_path=")
                        and value.endswith("/opensandbox-bundle.json")
                        for value in ek_values
                    ),
                    ek_values,
                )


if __name__ == "__main__":
    unittest.main()
