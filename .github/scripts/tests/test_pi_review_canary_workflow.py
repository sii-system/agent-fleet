import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

from workflow_helpers import workflow_step

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import pi_pr_target as target  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "self-hosted-llm-pr-review.yml"


class PiReviewCanaryWorkflowTest(unittest.TestCase):
    def test_report_upload_is_bounded_and_does_not_override_review_outcome(self) -> None:
        upload = workflow_step(WORKFLOW, "Save review evaluation report")
        self.assertIs(upload["continue-on-error"], True)
        self.assertEqual(upload["timeout-minutes"], 2)
        self.assertEqual(upload["if"], "always()")
        review = workflow_step(WORKFLOW, "Review pull request with pi agent")
        self.assertNotIn("continue-on-error", review)


class PiTargetTest(unittest.TestCase):
    def setUp(self):
        self.github = Mock()
        self.pull = {
            "number": 7,
            "state": "open",
            "draft": True,
            "base": {"repo": {"full_name": "owner/repo"}, "ref": "main", "sha": "b" * 40},
            "head": {"repo": {"id": 42}, "ref": "fork-branch", "sha": "a" * 40},
        }
        self.github.get_pull.return_value = self.pull
        self.run = {
            "event": "pull_request",
            "path": ".github/workflows/pi-pr-request.yml",
            "conclusion": "success",
            "pull_requests": [],
            "head_repository": {"id": 42},
            "head_sha": "a" * 40,
            "head_branch": "fork-branch",
            "display_title": "Pi opened #7",
        }

    def resolve(self, summary=False, **overrides):
        return target.resolve_target(
            self.github,
            "owner/repo",
            {"workflow_run": self.run | overrides},
            summary=summary,
        )

    def test_fork_without_associated_pr_list_resolves_only_live_numbers_and_revisions(self):
        expected = {
            "pull_request": {"number": 7, "base": {"sha": "b" * 40}, "head": {"sha": "a" * 40}}
        }
        self.assertEqual(self.resolve(), expected)
        self.assertEqual(self.resolve(summary=True), expected)
        self.assertEqual(self.resolve(display_title="Pi ready_for_review #7"), expected)
        self.assertIsNone(self.resolve(summary=True, display_title="Pi synchronize #7"))
        self.pull["base"]["ref"] = "release"
        self.assertIsNone(self.resolve(summary=True))

    def test_rejects_unrelated_runs_forged_titles_and_stale_heads(self):
        for change in (
            {"head_repository": {"id": 43}},
            {"head_repository": None},
            {"head_branch": "another"},
            {"head_sha": "c" * 40},
            {"pull_requests": [{"number": 8}]},
            {"display_title": "Pi opened #7\nevent_path=unexpected"},
            {"event": "push"},
            {"path": ".github/workflows/other.yml"},
            {"conclusion": "cancelled"},
        ):
            with self.subTest(change=change):
                self.assertIsNone(self.resolve(**change))
        self.pull["state"] = "closed"
        self.assertIsNone(self.resolve())

    def test_manual_canary_requires_open_pr_in_this_repository(self):
        def manual(number):
            return target.resolve_target(
                self.github,
                "owner/repo",
                {},
                summary=False,
                manual_number=number,
            )

        self.assertEqual(manual("7")["pull_request"]["head"]["sha"], "a" * 40)
        with self.assertRaises(ValueError):
            manual("0")
        self.pull["state"] = "closed"
        with self.assertRaises(ValueError):
            manual("7")
        self.pull["state"] = "open"
        self.pull["base"]["repo"]["full_name"] = "other/repo"
        with self.assertRaises(ValueError):
            manual("7")


if __name__ == "__main__":
    unittest.main()
