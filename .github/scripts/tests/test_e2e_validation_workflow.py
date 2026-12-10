import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from workflow_helpers import step_script, workflow_step

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "harbor-e2e-validation.yml"


class E2eValidationWorkflowTest(unittest.TestCase):
    def test_runfield_nightly_is_container_cache_only_with_docker_rollback(self):
        run = workflow_step(WORKFLOW, "Run Harbor benchmark")
        materialize = workflow_step(WORKFLOW, "Materialize Terminal-Bench for Runfield")
        workflow = WORKFLOW.read_text(encoding="utf-8")

        self.assertIn('"container"', workflow.split("runs-on:", 1)[1].splitlines()[0])
        self.assertIn('"bare-metal"', workflow.split("runs-on:", 1)[1].splitlines()[0])
        self.assertEqual(run["env"]["HARBOR_TASK_IMAGE_REQUIRE_PREBUILT"], "1")
        self.assertEqual(run["env"]["HARBOR_TASK_IMAGE_REGISTRY_TYPE"], "runfield")
        self.assertEqual(
            run["env"]["RUNFIELD_CONTROLLER_ENDPOINT"], "http://10.254.73.22:8080"
        )
        self.assertIn("secrets.RUNFIELD_USER", run["env"]["RUNFIELD_USER"])
        self.assertIn("vars.RUNFIELD_USER", run["env"]["RUNFIELD_USER"])
        self.assertIn("secrets.RUNFIELD_PASSWORD", run["env"]["RUNFIELD_PASSWORD"])
        prereq = workflow_step(WORKFLOW, "Validate prerequisites")["run"]
        self.assertNotIn("skopeo", prereq)
        self.assertIn("harbor\" download", materialize["run"])
        self.assertIn("terminal-bench/terminal-bench-2-1", materialize["run"])

    def test_host_capacity_selects_runfield_workers_and_routes_docker_helper(self):
        script = step_script(WORKFLOW, "Check host capacity")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = root / ".github/scripts/e2e_worker_capacity.py"
            helper.parent.mkdir(parents=True)
            helper.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "Path(os.environ['GITHUB_OUTPUT']).write_text("
                "f'workers=docker-helper:{sys.argv[1:]}\\n')\n",
                encoding="utf-8",
            )
            for backend, requested, expected in (
                ("runfield", "", "workers=40"),
                ("runfield", "16", "workers=16"),
                ("docker", "6", "workers=docker-helper:['--requested', '6']"),
            ):
                with self.subTest(backend=backend, requested=requested):
                    output = root / f"out-{backend}-{requested or 'default'}"
                    result = subprocess.run(
                        ["bash", "-c", script],
                        cwd=root,
                        env={
                            **os.environ,
                            "BACKEND": backend,
                            "REQUESTED_WORKERS": requested,
                            "GITHUB_OUTPUT": str(output),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text().strip(), expected)

            for invalid in ("0", "65", "abc"):
                with self.subTest(invalid=invalid):
                    output = root / f"out-invalid-{invalid}"
                    result = subprocess.run(
                        ["bash", "-c", script],
                        cwd=root,
                        env={
                            **os.environ,
                            "BACKEND": "runfield",
                            "REQUESTED_WORKERS": invalid,
                            "GITHUB_OUTPUT": str(output),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(output.exists())

    def test_full_task_timeouts_are_excluded_from_harbor_retries(self):
        env = workflow_step(WORKFLOW, "Run Harbor benchmark")["env"]
        excluded = env["HARBOR_RETRY_EXCLUDE_EXCEPTIONS"].split(",")
        self.assertIn("AgentTimeoutError", excluded)
        self.assertIn("VerifierTimeoutError", excluded)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process identities")
    def test_cleanup_waits_for_this_runs_sandbox_before_killing_session(self):
        cleanup = workflow_step(WORKFLOW, "Clean up")
        run_env = workflow_step(WORKFLOW, "Run Harbor benchmark")["env"]
        self.assertEqual(cleanup["if"], "always()")
        for key in ("ZELLIJ_SESSION_NAME", "OUTPUT_PATH"):
            self.assertEqual(cleanup["env"][key], run_env[key])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "run"
            other = root / "run-other"
            output.mkdir()
            other.mkdir()
            cli = root / "harbor"
            cli.write_text(
                "import os, signal, time\n"
                "from pathlib import Path\n"
                "output = Path(os.environ['OUTPUT_PATH'])\n"
                "def close(*_):\n"
                "    time.sleep(0.2)\n"
                "    (output / 'closed').touch()\n"
                "    raise SystemExit(0)\n"
                "signal.signal(signal.SIGTERM, close)\n"
                "(output / 'ready').touch()\n"
                "signal.pause()\n"
            )
            worker = root / "run_harbor_worker.sh"
            worker.write_text(
                "set -euo pipefail\n"
                "trap 'exit 0' TERM\n"
                '"$@"\n'
                'touch "$OUTPUT_PATH/claimed-again"\n'
            )
            zellij = root / "zellij"
            zellij.write_text(
                "#!/bin/bash\nset -euo pipefail\n"
                'if [[ "$1" == kill-session && ! -f "$OUTPUT_PATH/closed" ]]; then\n'
                '  echo "sandbox still open" >> "$EVENTS"\n'
                'fi\nprintf "%s %s\\n" "$@" >> "$EVENTS"\n'
            )
            zellij.chmod(0o755)
            docker = root / "docker"
            docker.write_text("#!/bin/bash\nset -euo pipefail\nexit 0\n")
            docker.chmod(0o755)
            env = {**os.environ, "OUTPUT_PATH": str(output),
                   "ZELLIJ_SESSION_NAME": "session", "EVENTS": str(root / "events"),
                   "PATH": f"{root}:{os.environ['PATH']}"}
            worker_env = {**env, "RUN_ID": "session"}
            command = [sys.executable, str(cli), "run"]
            with (
                subprocess.Popen(["bash", str(worker), *command], env=worker_env, start_new_session=True) as pane,
                subprocess.Popen(command, env={**worker_env, "OUTPUT_PATH": str(other)}) as unrelated,
            ):
                try:
                    deadline = time.monotonic() + 5
                    while not all((path / "ready").exists() for path in (output, other)):
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.02)
                    subprocess.run(["bash", "-c", cleanup["run"]], cwd=ROOT, env=env,
                                   check=True, capture_output=True, timeout=10)
                    self.assertEqual(pane.wait(timeout=1), 0)
                    self.assertFalse((output / "claimed-again").exists())
                    self.assertIsNone(unrelated.poll())
                    self.assertFalse((other / "closed").exists())
                    self.assertEqual((root / "events").read_text().splitlines(),
                                     ["kill-session session", "delete-session session"])
                finally:
                    try:
                        os.killpg(pane.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    unrelated.kill()

    def test_detached_benchmark_reports_exit_or_timeout_and_leaves_teardown_to_cleanup(self):
        run = step_script(WORKFLOW, "Run Harbor benchmark")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = root / "scripts/run_fleet.sh"
            launcher.parent.mkdir()
            launcher.write_text(
                "#!/bin/bash\nset -euo pipefail\n"
                '[[ "${!#}" == --detach ]]\n'
                'mkdir -p "$(dirname "$HARBOR_BENCHMARK_EXIT_FILE")"\n'
                'echo 124 > "$HARBOR_BENCHMARK_EXIT_FILE"\n'
            )
            launcher.chmod(0o755)
            zellij = root / "zellij"
            zellij.write_text(
                "#!/bin/bash\nset -euo pipefail\n"
                'echo "$*" >> "$RUNNER_TEMP/actions"\n'
                '[[ "$ACTIVE" == 1 ]]\n'
            )
            zellij.chmod(0o755)
            for active in ("0", "1"):
                with self.subTest(active=active):
                    result = subprocess.run(
                        ["bash", "-c", run], cwd=root, capture_output=True, text=True,
                        check=True, timeout=5, env={
                            **os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                            "API_KEY": "fake-key", "BASE_URL_RAW": "https://gateway.invalid",
                            "OPIK_URL": "", "AGENT": "claude-code", "TASKS": "fix-git",
                            "WORKERS": "1", "HARBOR_ENVIRONMENT_TYPE": "docker",
                            "OUTPUT_PATH": tmp, "ZELLIJ_SESSION_NAME": "session",
                            "RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(root / "output"),
                            "ACTIVE": active, "BENCHMARK_TIMEOUT": "0.5s",
                        },
                    )
                    self.assertEqual((root / "output").read_text(), "status=124\n")
                    self.assertEqual("exceeded" in result.stdout, active == "1")
                    self.assertNotIn("kill-session", (root / "actions").read_text())
                    (root / "output").unlink()

    def test_schedule_and_image_sync_share_the_same_supported_task_set(self):
        image_workflow = ROOT / ".github/workflows/harbor-terminalbench-images.yml"
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            env = {**os.environ, "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": tmp,
                   "RUN_ID": "test", "GITHUB_WORKSPACE": str(ROOT), "EVENT_NAME": "schedule",
                   "INPUT_TASKS": ""}
            subprocess.run(["bash", "-c", step_script(WORKFLOW, "Resolve run parameters")],
                           env=env, cwd=ROOT, check=True, capture_output=True)
            params = dict(line.split("=", 1) for line in output.read_text().splitlines())
            subprocess.run(["bash", "-c", step_script(image_workflow, "Resolve image task list")],
                           env=env, cwd=ROOT, check=True)
            tasks = params["tasks"].split(",")
            self.assertEqual(tasks, (Path(tmp) / "runfield-image-tasks.txt").read_text().splitlines())
            self.assertEqual(len(tasks), int(params["expected_trials"]))
            self.assertEqual(len(tasks), 86)
            self.assertIn("fix-git", tasks)
            self.assertTrue({"install-windows-3.11", "qemu-alpine-ssh", "qemu-startup"}.isdisjoint(tasks))

            dispatch_all_output = Path(tmp) / "dispatch-all-output"
            subprocess.run(
                ["bash", "-c", step_script(WORKFLOW, "Resolve run parameters")],
                env={**env, "GITHUB_OUTPUT": str(dispatch_all_output), "EVENT_NAME": "workflow_dispatch",
                     "INPUT_TASKS": "all"},
                cwd=ROOT, check=True, capture_output=True,
            )
            dispatch_all = dict(line.split("=", 1) for line in dispatch_all_output.read_text().splitlines())
            self.assertEqual(dispatch_all["tasks"].split(","), tasks)
            self.assertEqual(int(dispatch_all["expected_trials"]), 86)

    def test_publishes_redacted_joint_artifact_with_gate_fallback(self):
        script = step_script(WORKFLOW, "Publish run summary")
        joint = (ROOT / ".github/scripts/tests/fixtures/harbor-joint-summary.md").read_text()
        without_fixer = joint.split("\n## Fixer Results\n")[0] + "\n"
        for staging, report, gate_report, upload in (
            ("success", joint, "CI PASS", "success"),
            ("success", without_fixer, "CI FAIL", "success"),
            ("success", joint, "CI PASS", "failure"),
            ("failure", joint, "CI FAIL", "skipped"),
            ("skipped", joint, "", "skipped"),
            ("success", "", "CI PASS", "success"),
            ("skipped", "", "", "skipped"),
        ):
            with self.subTest(staging=staging, report=bool(report), upload=upload), tempfile.TemporaryDirectory() as tmp:
                staged = Path(tmp) / "staged"
                staged.mkdir()
                (staged / "summary.md").write_text(report)
                gate = Path(tmp) / "gate.md"
                gate.write_text(gate_report)
                destination = Path(tmp) / "summary.md"
                artifact_url = "https://example.com/artifact" if upload == "success" else ""
                gate_outcome = {"CI PASS": "success", "CI FAIL": "failure", "": "skipped"}[gate_report]
                result = subprocess.run(
                    ["bash", "-c", script], capture_output=True, text=True, check=False,
                    cwd=ROOT if staging == "success" else tmp,
                    env={**os.environ, "HEALTH_SUMMARY": str(gate),
                         "GITHUB_STEP_SUMMARY": str(destination), "JOB_STATUS": "failure",
                         "GATE_OUTCOME": gate_outcome,
                         "STAGING_OUTCOME": staging, "STAGED_ARTIFACTS": str(staged),
                         "ARTIFACT_URL": artifact_url, "ARTIFACT_OUTCOME": upload,
                         "RUN_URL": "https://example.com/run"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((staged / "summary.md").read_text(), report)
                rendered = destination.read_text()
                self.assertIn("[Run logs](https://example.com/run)", rendered)
                if upload == "success":
                    self.assertIn("[Download run artifacts](https://example.com/artifact)", rendered)
                else:
                    self.assertIn(f"Run artifacts: unavailable (upload step: {upload}).", rendered)
                    self.assertNotIn("[Download run artifacts]", rendered)
                if staging == "success" and report:
                    if report == joint:
                        location = "`fixer/fix-report-latest.md`"
                        location += (f" ([download run artifacts]({artifact_url}))" if artifact_url
                                     else " (artifact upload unavailable)")
                        self.assertIn(joint.replace("[fix-report-latest.md](fixer/fix-report-latest.md)", location), rendered)
                    else:
                        self.assertIn(without_fixer, rendered)
                        self.assertNotIn("## Fixer Results", rendered)
                else:
                    self.assertNotIn("A required dependency was unavailable.", rendered)
                    self.assertIn("Joint summary.md unavailable", rendered)
                if gate_report:
                    self.assertIn(gate_report, rendered)
                else:
                    self.assertIn("Pipeline validation report unavailable", rendered)

    def test_refreshes_and_exports_an_isolated_pinned_runner(self):
        script = step_script(WORKFLOW, "Validate prerequisites")
        for setup_status in (0, 1):
            with self.subTest(setup_status=setup_status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "scripts").mkdir()
                (root / "scripts/prerequisites.sh").write_text(
                    "set -euo pipefail\n"
                    "agent_fleet_bootstrap_setup_prerequisites() { :; }\n"
                )
                setup = root / "Agents/utils/common/Harbor/setup_runner_env.sh"
                setup.parent.mkdir(parents=True)
                setup.write_text(
                    "set -euo pipefail\n"
                    'printf "%s\\n%s\\n" "$HARBOR_RUNNER_HOST_DIR" '
                    '"$HARBOR_RUNNER_IMAGE_DIR" > "$RUNNER_TEMP/setup-paths"\n'
                    f"exit {setup_status}\n"
                )
                binaries = root / "bin"
                binaries.mkdir()
                for name in ("docker", "python3.12"):
                    binary = binaries / name
                    binary.write_text("#!/bin/bash\nset -euo pipefail\nexit 0\n")
                    binary.chmod(0o755)
                temp = root / "temp"
                temp.mkdir()
                env_file = temp / "env"
                result = subprocess.run(
                    ["bash", "-c", script], cwd=root,
                    env={**os.environ, "PATH": f"{binaries}:{os.environ['PATH']}",
                         "PYTHON_BIN": "python3.12", "RUNNER_TEMP": str(temp),
                         "BACKEND": "docker",
                         "GITHUB_ENV": str(env_file)},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, setup_status, result.stderr)
                host, image = (temp / "setup-paths").read_text().splitlines()
                self.assertEqual(Path(host).parent, temp)
                self.assertEqual(Path(image).parent, temp)
                self.assertNotEqual(host, image)
                if setup_status:
                    self.assertFalse(env_file.exists())
                else:
                    self.assertIn(f"HARBOR_RUNNER_HOST_DIR={host}\n", env_file.read_text())
                    self.assertIn(f"HARBOR_RUNNER_IMAGE_DIR={image}\n", env_file.read_text())


if __name__ == "__main__":
    unittest.main()
