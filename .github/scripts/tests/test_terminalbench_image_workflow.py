import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from workflow_helpers import step_script, workflow_step

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/harbor-terminalbench-images.yml"


class TerminalBenchImageWorkflowTest(unittest.TestCase):
    def test_image_sync_is_manual_bare_metal_and_targets_runfield(self):
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        job = workflow["jobs"]["sync"]
        self.assertIn("bare-metal", job["runs-on"])
        self.assertNotIn("schedule", workflow["on"])

        project = workflow_step(WORKFLOW, "Ensure Runfield Registry project")
        sync = workflow_step(WORKFLOW, "Build and upload missing images")
        self.assertIn("10.254.73.22:8080", project["run"])
        self.assertIn("secrets.RUNFIELD_USER", project["env"]["RUNFIELD_USER"])
        self.assertIn("vars.RUNFIELD_USER", project["env"]["RUNFIELD_USER"])
        self.assertIn("vars.RUNFIELD_USER", sync["env"]["YICLOUD_HARBOR_USERNAME"])
        self.assertEqual(sync["env"]["HARBOR_TASK_IMAGE_REGISTRY_TYPE"], "runfield")
        self.assertEqual(sync["env"]["YICLOUD_HARBOR_PROJECT"], "terminal-bench21")

    def test_build_and_upload_step_scopes_builder_and_forwards_runfield_flags(self):
        sync_env = workflow_step(WORKFLOW, "Build and upload missing images")["env"]
        script = step_script(WORKFLOW, "Build and upload missing images")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bins = root / "bin"
            runner_bin = root / "runner/bin"
            bins.mkdir(parents=True)
            runner_bin.mkdir(parents=True)
            docker_log = root / "docker.log"
            python_log = root / "python.json"

            docker = bins / "docker"
            docker.write_text(
                "#!/bin/bash\nset -euo pipefail\n"
                'printf "%s\\n" "$*" >> "$DOCKER_LOG"\n',
                encoding="utf-8",
            )
            docker.chmod(0o755)

            fake_python = runner_bin / "python"
            fake_python.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "Path(os.environ['PYTHON_LOG']).write_text(json.dumps({\n"
                "    'argv': sys.argv[1:],\n"
                "    'buildx_builder': os.environ.get('BUILDX_BUILDER'),\n"
                "    'registry_type': os.environ.get('HARBOR_TASK_IMAGE_REGISTRY_TYPE'),\n"
                "}))\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)

            base_env = {
                **os.environ,
                "PATH": f"{bins}:{os.environ['PATH']}",
                "DOCKER_LOG": str(docker_log),
                "PYTHON_LOG": str(python_log),
                "RUNNER_TEMP": str(root / "temp"),
                "HARBOR_RUNNER_HOST_DIR": str(root / "runner"),
                "GITHUB_RUN_ID": "42",
                "GITHUB_RUN_ATTEMPT": "2",
                "YICLOUD_HARBOR_HOST": sync_env["YICLOUD_HARBOR_HOST"],
                "YICLOUD_HARBOR_PROJECT": sync_env["YICLOUD_HARBOR_PROJECT"],
                "YICLOUD_HARBOR_TLS_VERIFY": sync_env["YICLOUD_HARBOR_TLS_VERIFY"],
                "HARBOR_TASK_IMAGE_REGISTRY_TYPE": sync_env["HARBOR_TASK_IMAGE_REGISTRY_TYPE"],
                "DATASET_PATH": str(root / "dataset"),
                "TASK_LIST": str(root / "tasks.txt"),
                "BUILD_CONCURRENCY": "4",
                "FORCE_BUILD": "true",
            }
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=root,
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            docker_calls = docker_log.read_text().splitlines()
            self.assertEqual(
                docker_calls,
                [
                    "buildx create --name tb21-images-42-2 --driver docker-container --driver-opt network=host",
                    "buildx rm tb21-images-42-2",
                ],
            )
            invocation = json.loads(python_log.read_text())
            self.assertEqual(invocation["buildx_builder"], "tb21-images-42-2")
            self.assertEqual(invocation["registry_type"], "runfield")
            self.assertEqual(
                invocation["argv"],
                [
                    "Agents/utils/common/Harbor/task_image_manager/dataset_cli.py",
                    str(root / "dataset"),
                    "terminalbench21",
                    "--task-list",
                    str(root / "tasks.txt"),
                    "--concurrency",
                    "4",
                    "--prebuild-root",
                    str(root / "temp/runfield-image-sync"),
                    "--registry",
                    "10.254.73.22:8080",
                    "--project",
                    "terminal-bench21",
                    "--cache-root",
                    str(root / "temp/runfield-image-cache"),
                    "--no-registry-tls-verify",
                    "--force",
                ],
            )

            docker_log.unlink()
            bad = subprocess.run(
                ["bash", "-c", script],
                cwd=root,
                env={**base_env, "BUILD_CONCURRENCY": "17"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertFalse(docker_log.exists())


if __name__ == "__main__":
    unittest.main()
