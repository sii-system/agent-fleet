import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import yaml
from workflow_helpers import step_script, workflow_step

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "harbor-e2e-validation.yml"


class E2eValidationWorkflowTest(unittest.TestCase):
    def test_download_retry_discards_partial_extraction(self):
        with patch.object(sys, "path", [str(ROOT / ".github/scripts"), *sys.path]):
            import runfield_download as download

        task = SimpleNamespace(name="fix-git", get_name=lambda: "terminal-bench/fix-git")
        registry = SimpleNamespace(download_dataset_files=AsyncMock())
        attempts = []

        async def fetch(*, task_ids, output_dir, export):
            partial = output_dir / "fix-git"
            partial.mkdir()
            attempts.append(partial)
            if len(attempts) == 1:
                (partial / "partial").touch()
                raise ConnectionError("stream closed")
            (partial / "task.toml").touch()

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("harbor.tasks.client.TaskClient.download_tasks", side_effect=fetch),
            patch("harbor.auth.client.reset_client"),
            patch("asyncio.sleep"),
        ):
            dest = Path(tmp)
            asyncio.run(download.export_tasks(registry, SimpleNamespace(files=[]), [task], dest))
            self.assertEqual(list(dest.rglob("task.toml")), [dest / "fix-git/task.toml"])
            self.assertFalse(any(dest.rglob("partial")))

    def test_host_capacity_selects_runfield_workers_and_routes_docker_helper(self):
        script = step_script(WORKFLOW, "Check host capacity")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = root / ".github/scripts/e2e_worker_capacity.py"
            helper.parent.mkdir(parents=True)
            helper.write_text(
                "import os, sys\nfrom pathlib import Path\n"
                "Path(os.environ['GITHUB_OUTPUT']).write_text(f'workers=docker:{sys.argv[1:]}\\n')\n",
                encoding="utf-8",
            )
            for backend, requested, expected in (
                ("runfield", "", "workers=40"),
                ("runfield", "16", "workers=16"),
                ("docker", "6", "workers=docker:['--requested', '6']"),
            ):
                output = root / f"out-{backend}-{requested or 'default'}"
                result = subprocess.run(
                    ["bash", "-c", script], cwd=root, capture_output=True, text=True, check=False,
                    env={**os.environ, "BACKEND": backend, "REQUESTED_WORKERS": requested, "GITHUB_OUTPUT": str(output)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text().strip(), expected)

    def test_runfield_launch_uses_prebuilt_worker_queue_and_materialized_tasks(self):
        step = workflow_step(WORKFLOW, "Run Harbor benchmark")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            resolver = root / ".github/scripts/runfield_resolve_toolkits.py"
            resolver.parent.mkdir(parents=True)
            resolver.write_text("print('claude-code-toolkit')\n")
            script = """
timeout() {
    [[ "$HARBOR_TASK_IMAGE_REQUIRE_PREBUILT" == 1 &&
       "$HARBOR_TASK_IMAGE_REGISTRY_TYPE" == runfield &&
       "$HARBOR_NATIVE_CONCURRENCY" == 0 &&
       "$RUNFIELD_TOOLKITS" == claude-code-toolkit ]] || return 1
    [[ ",$HARBOR_RETRY_EXCLUDE_EXCEPTIONS," == *,AgentTimeoutError,* &&
       ",$HARBOR_RETRY_EXCLUDE_EXCEPTIONS," == *,VerifierTimeoutError,* ]] || return 1
    [[ "$*" == *"scripts/run_fleet.sh --taskset $RUNFIELD_DATASET_PATH --agent claude-code --workers 1 --task fix-git"* ]]
}
""" + step["run"]
            subprocess.run(
                ["bash", "-c", script], cwd=root, check=True, capture_output=True,
                env={**os.environ, **step["env"], "HARBOR_ENVIRONMENT_TYPE": "runfield",
                     "RUNFIELD_USER": "fake", "RUNFIELD_PASSWORD": "fake",
                     "API_KEY": "fake", "RUNFIELD_DATASET_PATH": str(root / "tasks"),
                     "AGENT": "claude-code", "WORKERS": "1", "TASKS": "fix-git",
                     "RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(root / "output")},
            )
            self.assertEqual((root / "output").read_text(), "status=0\n")

    def test_schedule_runs_runfield_matching_image_sync_and_docker_is_opt_in(self):
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        backend_input = workflow["on"]["workflow_dispatch"]["inputs"]["backend"]
        self.assertEqual(backend_input["default"], "runfield")
        self.assertEqual(backend_input["options"], ["runfield", "docker"])

        job = workflow["jobs"]["e2e"]
        self.assertIn("inputs.backend || 'runfield'", workflow["concurrency"]["group"])
        self.assertIn("inputs.backend || 'runfield'", job["runs-on"])
        self.assertIn("inputs.backend || 'runfield'", job["timeout-minutes"])
        self.assertIn("inputs.backend || 'runfield'", workflow_step(WORKFLOW, "Check disk headroom")["if"])
        self.assertIn(
            "inputs.backend || 'runfield'",
            workflow_step(WORKFLOW, "Check host capacity")["env"]["REQUESTED_WORKERS"],
        )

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
            self.assertEqual(params["backend"], "runfield")
            self.assertEqual(tasks, (Path(tmp) / "runfield-image-tasks.txt").read_text().splitlines())
            self.assertEqual(len(tasks), int(params["expected_trials"]))
            self.assertEqual(len(tasks), 86)
            self.assertIn("fix-git", tasks)
            self.assertTrue({"install-windows-3.11", "qemu-alpine-ssh", "qemu-startup"}.isdisjoint(tasks))

            docker_all_output = Path(tmp) / "docker-all-output"
            subprocess.run(
                ["bash", "-c", step_script(WORKFLOW, "Resolve run parameters")],
                env={**env, "GITHUB_OUTPUT": str(docker_all_output), "EVENT_NAME": "workflow_dispatch",
                     "INPUT_BACKEND": "docker", "INPUT_TASKS": "all"},
                cwd=ROOT, check=True, capture_output=True,
            )
            docker_all = dict(line.split("=", 1) for line in docker_all_output.read_text().splitlines())
            self.assertEqual(docker_all["backend"], "docker")
            self.assertEqual(docker_all["tasks"], "")
            self.assertEqual(int(docker_all["expected_trials"]), 89)

    def test_task_selection_cannot_inject_workflow_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            result = subprocess.run(
                ["bash", "-c", step_script(WORKFLOW, "Resolve run parameters")],
                env={**os.environ, "GITHUB_OUTPUT": str(output), "RUN_ID": "test",
                     "GITHUB_WORKSPACE": str(ROOT), "EVENT_NAME": "workflow_dispatch",
                     "INPUT_TASKS": "fix-git\nbackend=runfield", "INPUT_BACKEND": "docker"},
                cwd=ROOT, capture_output=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())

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
