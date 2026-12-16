"""Keep workflow security policies without duplicating workflow configuration."""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github/workflows"


class WorkflowPolicyTest(unittest.TestCase):
    def test_actions_are_pinned_and_checkout_does_not_persist_credentials(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
            for job in workflow["jobs"].values():
                for step in job.get("steps", []):
                    action = step.get("uses")
                    if not action or action.startswith("./"):
                        continue
                    with self.subTest(workflow=path.name, action=action):
                        self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$")
                        if action.startswith("actions/checkout@"):
                            self.assertIs(step["with"]["persist-credentials"], False)

    def test_pr_checks_use_hosted_runners_and_read_only_permissions(self):
        for name in ("pr-validation.yml", "ruff.yml"):
            with self.subTest(workflow=name):
                workflow = yaml.safe_load((WORKFLOWS / name).read_text())
                self.assertIn("pull_request", workflow["on"])
                self.assertNotIn("pull_request_target", workflow["on"])
                self.assertEqual(workflow["permissions"], {"contents": "read"})
                for job in workflow["jobs"].values():
                    self.assertTrue(job["runs-on"].startswith("ubuntu-"))
                    self.assertNotIn("permissions", job)

    def test_pi_request_is_unprivileged_and_consumers_use_default_branch_code(self):
        request = yaml.safe_load((WORKFLOWS / "pi-pr-request.yml").read_text())
        self.assertEqual(set(request["on"]), {"pull_request"})
        self.assertEqual(request["permissions"], {})
        for job in request["jobs"].values():
            self.assertTrue(job["runs-on"].startswith("ubuntu-"))
            self.assertNotIn("permissions", job)
            self.assertNotIn("environment", job)

        for name in ("self-hosted-llm-pr-review.yml", "pi-pr-summary.yml"):
            with self.subTest(workflow=name):
                workflow = yaml.safe_load((WORKFLOWS / name).read_text())
                self.assertLessEqual(set(workflow["on"]), {"workflow_run", "workflow_dispatch"})
                self.assertEqual(workflow["on"]["workflow_run"]["workflows"], [request["name"]])
                self.assertEqual(
                    workflow["permissions"], {"contents": "read", "pull-requests": "write"}
                )
                for job in workflow["jobs"].values():
                    self.assertNotIn("permissions", job)
                    self.assertTrue({"self-hosted", "container", "code-review"}.issubset(job["runs-on"]))
                    checkouts = [
                        step for step in job["steps"]
                        if step.get("uses", "").startswith("actions/checkout@")
                    ]
                    self.assertEqual(len(checkouts), 1)
                    self.assertEqual(checkouts[0]["with"]["ref"], "${{ github.sha }}")
                    for step in job["steps"]:
                        if "LLM_REVIEW_API_KEY" in step.get("env", {}):
                            self.assertIn("steps.target.outputs.event_path", step["if"])
                            if name == "self-hosted-llm-pr-review.yml":
                                self.assertIn("--no-tools", step["run"])

    def test_benchmarks_preserve_shared_hosts_and_redact_before_upload(self):
        for name in ("harbor-e2e-validation.yml", "harbor-self-hosted-nightly.yml"):
            with self.subTest(workflow=name):
                workflow = yaml.safe_load((WORKFLOWS / name).read_text())
                self.assertEqual(set(workflow["on"]), {"workflow_dispatch", "schedule"})
                self.assertEqual(workflow["permissions"], {"contents": "read"})
                self.assertIs(workflow["concurrency"]["cancel-in-progress"], False)
                for job_id, job in workflow["jobs"].items():
                    self.assertEqual(job["environment"], "self-hosted-env")
                    steps = job["steps"]
                    uploads = [s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")]
                    if job_id == "prepare":
                        # Only the short-lived task definitions may bypass run log redaction.
                        self.assertIn("bare-metal", job["runs-on"])
                        (selection,) = uploads
                        self.assertEqual(selection["with"]["path"], "${{ runner.temp }}/selection.tar")
                        self.assertEqual(selection["with"]["retention-days"], 1)
                    elif job_id == "cleanup-images":
                        self.assertIn("container", job["runs-on"])
                        self.assertFalse(uploads)
                        self.assertIn("always()", job["if"])
                    else:
                        self.assertIn("bare-metal", job["runs-on"])
                        self.assertIn("container", job["runs-on"])
                        names = [step.get("name") for step in steps]
                        self.assertLess(names.index("Clean up"), names.index("Stage and redact artifacts"))
                        self.assertLess(names.index("Stage and redact artifacts"), names.index("Upload run artifacts"))
                        (upload,) = uploads
                        self.assertIn("steps.stage.outcome == 'success'", upload["if"])
                        self.assertEqual(upload["with"]["path"], "${{ env.staged }}")
                        self.assertEqual(steps[-1]["if"], "always()")
                    for step in steps:
                        code = "\n".join(
                            line for line in step.get("run", "").splitlines()
                            if not line.lstrip().startswith("#")
                        )
                        self.assertIsNone(re.search(r"\bdocker\s+(?:container|image|system)\s+prune\b", code))


if __name__ == "__main__":
    unittest.main()
