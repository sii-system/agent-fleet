import unittest
from pathlib import Path

import yaml
from workflow_helpers import workflow_step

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
        self.assertIn("dataset_cli.py", sync["run"])


if __name__ == "__main__":
    unittest.main()
