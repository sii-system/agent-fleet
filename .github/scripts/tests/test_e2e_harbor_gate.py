import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
MODULE_PATH = ROOT / ".github" / "scripts" / "e2e_harbor_gate.py"

spec = importlib.util.spec_from_file_location("e2e_harbor_gate", MODULE_PATH)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def summary(
    status="complete",
    exit_code="0",
    total=89,
    completed=89,
    errored=4,
    cancelled=1,
    retries=2,
    mean_reward="0.42",
    counts=True,
    include_totals=True,
):
    lines = [
        f"status:      {status}",
        "finished_at: 2026-08-19T18:37:00Z",
        "RUN_ID:      e2e-1-1",
        "AGENT:       claude-code",
        "DATASET_NAME: terminal-bench/terminal-bench-2-1",
        "MODEL:       deepseekv4-flash-0731",
        f"harbor_exit_code: {exit_code}",
        "",
    ]
    if status != "complete":
        lines.extend(["failure_reason: Harbor exited without an aggregate result", ""])
    if not include_totals:
        lines.append("Harbor result summary: unavailable")
    else:
        lines.extend(
            [
                f"total:      {total}",
                f"completed:  {completed}",
                f"errored:    {errored}",
                f"cancelled:  {cancelled}",
                f"retries:    {retries}",
                f"mean_reward: {mean_reward}",
                "reward counts:",
            ]
        )
        if counts:
            lines.extend(["  reward=0.0: 50", "  reward=1.0: 35"])
        else:
            lines.append("  unavailable")
        lines.extend(["", "Harbor stats:", "{", f'  "n_completed_trials": {completed}', "}"])
    lines.extend(
        ["", "result paths:", "  output:          /runs/x", "  job:             /jobs/x"]
    )
    return "\n".join(lines) + "\n"


class ParseSummaryTest(unittest.TestCase):
    def test_reads_column_zero_fields(self):
        fields = gate.parse_summary(summary())
        self.assertEqual(fields["status"], "complete")
        self.assertEqual(fields["total"], "89")
        self.assertEqual(fields["harbor_exit_code"], "0")
        self.assertEqual(fields["mean_reward"], "0.42")

    def test_ignores_labels_containing_spaces(self):
        # "reward counts:", "Harbor stats:" and "result paths:" are section
        # headings, not fields, and must not become keys.
        fields = gate.parse_summary(summary())
        for absent in ("reward", "Harbor", "result"):
            self.assertNotIn(absent, fields)

    def test_ignores_indented_lines(self):
        fields = gate.parse_summary(summary())
        self.assertNotIn("output", fields)

    def test_first_occurrence_wins(self):
        text = summary() + "status:      failed\n"
        self.assertEqual(gate.parse_summary(text)["status"], "complete")

    def test_missing_totals_block_yields_no_total(self):
        fields = gate.parse_summary(summary(include_totals=False))
        self.assertNotIn("total", fields)


class RewardCountsTest(unittest.TestCase):
    def test_reads_the_indented_reward_histogram(self):
        self.assertEqual(
            gate.parse_reward_counts(summary()), {"0.0": 50, "1.0": 35}
        )

    def test_unavailable_histogram_is_empty(self):
        self.assertEqual(gate.parse_reward_counts(summary(counts=False)), {})


class IntFieldTest(unittest.TestCase):
    def test_reads_an_integer(self):
        self.assertEqual(gate.int_field({"total": "89"}, "total"), 89)

    def test_absent_is_none(self):
        self.assertIsNone(gate.int_field({}, "total"))

    def test_non_numeric_is_none(self):
        self.assertIsNone(gate.int_field({"total": "many"}, "total"))


class QueueGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.queue = self.root / "queue" / "claude-code"
        self.queue.mkdir(parents=True)
        (self.root / "tasks.txt").write_text("fix-git\nsecond\n")
        self.done = self.queue / "done.txt"
        self.first = "1\tfix-git\t1.0\t\t/result.json\n"
        self.done.write_text(self.first + "2\tsecond\t0.0\t\t/result.json\n")
        self.failed = self.queue / "failed.txt"
        self.failed.write_text("")
        self.summary = (
            "finished_at: 2026-12-12T04:15:30Z\nAGENT: claude-code\n"
            "total: 2\nclaimed: 2\nremaining: 0\nrunning: 0\ndone: 2\nfailed: 0\n"
        )

    def test_queue_accepts_zero_and_fractional_rewards_and_checks_expected_trials(self):
        verdict = gate.evaluate(self.summary, queue=self.queue, expected_trials=2)
        self.assertTrue(verdict.passed, verdict.reasons)
        self.assertEqual(float(verdict.stats["mean_reward"]), 0.5)
        self.done.write_text(self.first + "2\tsecond\t0.25\t\t/result.json\n")
        self.assertEqual(float(gate.evaluate(self.summary, queue=self.queue).stats["mean_reward"]), 0.625)
        self.assertFalse(gate.evaluate(self.summary, queue=self.queue, expected_trials=3).passed)
        self.assertFalse(gate.evaluate(self.summary, queue=self.queue, harbor_status=1).passed)

    def test_queue_rejects_nonfinite_rewards(self):
        self.done.write_text(self.first + "2\tsecond\tnan\t\t/result.json\n")
        with self.assertRaisesRegex(ValueError, "invalid worker reward"):
            gate.evaluate(self.summary, queue=self.queue)

    def test_worker_exceptions_and_failed_jobs_are_harness_errors(self):
        self.done.write_text("1\tfix-git\t\tCancelledError\t/result.json\n")
        self.failed.write_text("2\tsecond\t1\n")
        report = self.summary.replace("done: 2\nfailed: 0", "done: 1\nfailed: 1")
        verdict = gate.evaluate(report, queue=self.queue)
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.stats["unresolved"], 2)
        self.assertEqual(verdict.stats["cancelled"], 1)

    def test_missing_or_duplicate_records_cannot_pass(self):
        (self.root / "summary.txt").write_text(self.summary)
        for content in (self.first, self.first * 2):
            self.done.write_text(content)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gate.main([
                    "--output-path", str(self.root), "--queue-agent", "claude-code",
                ]), 1)

    def test_queue_accepts_multimetric_verifier_rewards(self):
        first_result = self.root / "jobs" / "t1" / "result.json"
        second_result = self.root / "jobs" / "t2" / "result.json"
        first_result.parent.mkdir(parents=True)
        second_result.parent.mkdir(parents=True)
        first_result.write_text(json.dumps({
            "exception_info": None,
            "verifier_result": {"rewards": {"core_pass_rate": 1.0, "erosion": 0.5}},
        }))
        second_result.write_text(json.dumps({
            "exception_info": None,
            "verifier_result": {"rewards": {"core_pass_rate": 0, "erosion": 0.25}},
        }))
        self.done.write_text(
            f"1\tfix-git\t\t\t{first_result}\n"
            f"2\tsecond\t\t\t{second_result}\n"
        )
        verdict = gate.evaluate(self.summary, queue=self.queue, expected_trials=2)
        self.assertTrue(verdict.passed, verdict.reasons)
        self.assertEqual(verdict.stats["errored"], 0)
        self.assertEqual(verdict.stats["mean_reward"], "unavailable")
        self.assertEqual(verdict.stats["rewards"], {})

    def test_queue_rejects_invalid_or_out_of_root_multimetric_results(self):
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        outside = Path(outside_dir.name) / "result.json"
        outside.write_text(json.dumps({
            "exception_info": None,
            "verifier_result": {"rewards": {"core_pass_rate": 1.0}},
        }))
        local = self.root / "jobs" / "t2" / "result.json"
        local.parent.mkdir(parents=True)

        cases = [
            ("empty_rewards", local, json.dumps({"exception_info": None, "verifier_result": {"rewards": {}}})),
            ("bool_metric", local, json.dumps({"exception_info": None, "verifier_result": {"rewards": {"ok": True}}})),
            ("nonfinite_metric", local, '{"exception_info": null, "verifier_result": {"rewards": {"s": NaN}}}'),
            ("exception_set", local, json.dumps({
                "exception_info": {"exception_type": "RuntimeError"},
                "verifier_result": {"rewards": {"core_pass_rate": 1.0}},
            })),
            ("missing_file", self.root / "jobs" / "missing.json", None),
            ("outside_run_root", outside, None),
        ]
        for label, path, body in cases:
            with self.subTest(case=label):
                if body is not None:
                    path.write_text(body)
                self.done.write_text(self.first + f"2\tsecond\t\t\t{path}\n")
                verdict = gate.evaluate(self.summary, queue=self.queue)
                self.assertFalse(verdict.passed)
                self.assertEqual(verdict.stats["errored"], 1)


class EvaluateTest(unittest.TestCase):
    def test_harbor_job_stats_retry_contract(self):
        # Run with the pinned Harbor runner as well as the portable test suite.
        # Only Harbor itself knows whether a retry removes previous errors.
        try:
            from harbor.models.job.result import JobStats
        except ModuleNotFoundError as exc:
            if exc.name != "harbor":
                raise
            self.skipTest("requires the pinned Harbor runner environment")

        def trial(name, error=None):
            return SimpleNamespace(
                trial_name=name,
                agent_info=SimpleNamespace(name="test", model_info=None),
                source="test",
                verifier_result=None if error else SimpleNamespace(rewards={"reward": 1}),
                exception_info=SimpleNamespace(exception_type=error) if error else None,
                compute_token_cost_totals=lambda: (None, None, None, None),
            )

        for final_error in (None, "RuntimeError", "CancelledError"):
            with self.subTest(final_error=final_error):
                stats = JobStats()
                stats.increment(trial("trial-1"))
                previous = trial("trial-2", "RuntimeError")
                stats.increment(previous)
                self.assertEqual(stats.n_completed_trials, 2)
                self.assertEqual(stats.n_errored_trials, 1)
                stats.remove_trial(previous)
                self.assertEqual(stats.n_completed_trials, 1)
                self.assertEqual(stats.n_errored_trials, 0)
                stats.increment(trial("trial-2", final_error))
                verdict = gate.evaluate(summary(
                    total=2,
                    completed=stats.n_completed_trials,
                    errored=stats.n_errored_trials,
                    cancelled=stats.n_cancelled_trials,
                    retries=1,
                ))
                self.assertEqual(verdict.passed, final_error is None, verdict.reasons)

    def test_a_healthy_run_passes(self):
        # All trials finished; four final errors are within the allowance of 8.
        verdict = gate.evaluate(summary())
        self.assertTrue(verdict.passed, verdict.reasons)
        self.assertEqual(verdict.stats["unresolved"], 4)

    def test_missing_summary_fails(self):
        verdict = gate.evaluate(None)
        self.assertFalse(verdict.passed)
        self.assertIn("summary.txt", verdict.reasons[0])

    def test_incomplete_status_fails_and_quotes_the_reason(self):
        verdict = gate.evaluate(summary(status="failed"))
        self.assertFalse(verdict.passed)
        self.assertTrue(any("not 'complete'" in r for r in verdict.reasons))
        self.assertTrue(any("aggregate result" in r for r in verdict.reasons))

    def test_nonzero_harbor_exit_code_fails(self):
        verdict = gate.evaluate(summary(exit_code="2"))
        self.assertFalse(verdict.passed)
        self.assertTrue(any("exited with code 2" in r for r in verdict.reasons))

    def test_absent_totals_block_fails(self):
        verdict = gate.evaluate(summary(include_totals=False))
        self.assertFalse(verdict.passed)
        self.assertTrue(any("no aggregate result" in r for r in verdict.reasons))

    def test_zero_trials_fails(self):
        verdict = gate.evaluate(
            summary(total=0, completed=0, errored=0, cancelled=0, counts=False)
        )
        self.assertFalse(verdict.passed)
        self.assertTrue(any("no trials ran" in r for r in verdict.reasons))

    def test_a_recovered_retry_passes(self):
        # Harbor removes the previous exception before recording a retry result.
        verdict = gate.evaluate(summary(total=2, completed=2, errored=0, cancelled=0, retries=1))
        self.assertTrue(verdict.passed, verdict.reasons)
        self.assertEqual(verdict.stats["unresolved"], 0)

    def test_a_full_nightly_that_recovers_every_error_passes(self):
        # 89 trials, 12 transient errors all retried to completion.
        verdict = gate.evaluate(
            summary(total=89, completed=89, errored=0, cancelled=0, retries=12)
        )
        self.assertTrue(verdict.passed, verdict.reasons)

    def test_all_terminal_results_errored_is_not_a_healthy_run(self):
        verdict = gate.evaluate(summary(total=20, completed=20, errored=20, cancelled=0, retries=0, counts=False))
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.stats["unresolved"], 20)

    def test_retries_do_not_hide_remaining_errors(self):
        verdict = gate.evaluate(summary(total=20, completed=20, errored=20, cancelled=0, retries=40, counts=False))
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.stats["unresolved"], 20)

    def test_pending_and_errored_trials_are_both_failures(self):
        verdict = gate.evaluate(summary(total=20, completed=18, errored=2, cancelled=0))
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.stats["unresolved"], 4)

    def test_cancelled_errors_are_not_counted_twice(self):
        verdict = gate.evaluate(summary(total=20, completed=20, errored=2, cancelled=2))
        self.assertTrue(verdict.passed, verdict.reasons)
        self.assertEqual(verdict.stats["unresolved"], 2)

    def test_missing_trials_fail(self):
        # A shortfall means trials vanished rather than being retried.
        verdict = gate.evaluate(summary(completed=10, errored=0, cancelled=0))
        self.assertFalse(verdict.passed)
        self.assertTrue(any("unaccounted for" in r for r in verdict.reasons))

    def test_terminal_errors_cannot_hide_a_missing_trial(self):
        for cancelled in (0, 1):
            with self.subTest(cancelled=cancelled):
                verdict = gate.evaluate(
                    summary(total=20, completed=19, errored=1, cancelled=cancelled),
                    expected_trials=20,
                )
                self.assertEqual(verdict.stats["unresolved"], 2)
                self.assertEqual(verdict.stats["unresolved_allowed"], 2)
                self.assertFalse(verdict.passed)
                self.assertIn("trials unaccounted for: 19 of 20 recorded", verdict.reasons)

    def test_final_error_after_retry_is_not_a_recovered_run(self):
        # The compose-wrapper fixture has a final RuntimeError for trial-2,
        # alongside trial-1's reward, even though one retry occurred.
        verdict = gate.evaluate(
            summary(total=2, completed=2, errored=1, cancelled=0, retries=1)
        )
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.stats["unresolved"], 1)

    def test_never_completed_over_allowance_fails(self):
        # 9 of 89 never completed, exceeding the allowance of 8.
        verdict = gate.evaluate(summary(completed=89, errored=9, cancelled=0))
        self.assertFalse(verdict.passed)
        self.assertTrue(
            any("9 of 89 trials failed or never completed" in r for r in verdict.reasons)
        )

    def test_never_completed_at_allowance_passes(self):
        # 8 of 89 is exactly the allowance and must not fail.
        verdict = gate.evaluate(summary(completed=89, errored=8, cancelled=0))
        self.assertTrue(verdict.passed, verdict.reasons)

    def test_cancelled_trials_count_as_never_completed(self):
        verdict = gate.evaluate(summary(total=89, completed=89, errored=9, cancelled=9))
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.stats["unresolved"], 9)

    def test_expected_trial_count_mismatch_fails(self):
        # Task selection silently not reaching Harbor: 89 ran, 4 requested.
        verdict = gate.evaluate(summary(), expected_trials=4)
        self.assertFalse(verdict.passed)
        self.assertTrue(any("expected 4 trials" in r for r in verdict.reasons))

    def test_expected_trial_count_match_passes(self):
        verdict = gate.evaluate(summary(), expected_trials=89)
        self.assertTrue(verdict.passed, verdict.reasons)

    def test_expected_trial_count_is_optional(self):
        verdict = gate.evaluate(summary(), expected_trials=None)
        self.assertTrue(verdict.passed, verdict.reasons)

    def test_failure_reason_quotes_counts_not_a_rounded_percentage(self):
        # 9/89 rounds to 10%, so a percentage would read "10% exceeds 10%".
        verdict = gate.evaluate(summary(completed=89, errored=9, cancelled=0))
        reason = next(r for r in verdict.reasons if "never completed" in r)
        self.assertNotIn("%", reason)

    def test_all_trials_unsolved_still_passes(self):
        # Every trial completed with reward 0: a model signal, not a fleet bug.
        text = summary(completed=89, errored=0, cancelled=0, mean_reward="0.0")
        verdict = gate.evaluate(text)
        self.assertTrue(verdict.passed, verdict.reasons)

    def test_reasons_accumulate(self):
        verdict = gate.evaluate(summary(status="failed", exit_code="3"))
        self.assertGreaterEqual(len(verdict.reasons), 2)

    def test_a_nonzero_shell_status_fails_an_otherwise_clean_run(self):
        # Isolates the shell-status check: zellij died after the summary landed.
        verdict = gate.evaluate(summary(), harbor_status=2)
        self.assertFalse(verdict.passed)
        self.assertTrue(
            any("exited with status 2" in r for r in verdict.reasons)
        )

    def test_tolerance_is_configurable(self):
        text = summary(completed=89, errored=9, cancelled=0)
        self.assertTrue(
            gate.evaluate(text, max_harness_failure_ratio=0.5).passed
        )


class RenderSummaryTest(unittest.TestCase):
    def test_pass_renders_a_table_and_the_reward_distribution(self):
        rendered = gate.render_summary(gate.evaluate(summary()))
        self.assertIn("PASS", rendered)
        self.assertIn("| Metric | Value |", rendered)
        self.assertIn("reward=0.0", rendered)

    def test_fail_lists_reasons(self):
        rendered = gate.render_summary(gate.evaluate(summary(status="failed")))
        self.assertIn("FAIL", rendered)
        self.assertIn("### Why this failed", rendered)

    def test_renders_without_a_summary_file(self):
        # stats is nearly empty here; every lookup must be guarded.
        rendered = gate.render_summary(gate.evaluate(None))
        self.assertIn("FAIL", rendered)


class MainTest(unittest.TestCase):
    def _run(self, tmp, text, extra=None):
        output = Path(tmp) / "runs" / "e2e-1-1"
        output.mkdir(parents=True)
        if text is not None:
            (output / "summary.txt").write_text(text, encoding="utf-8")
        step = Path(tmp) / "step.md"
        argv = ["--output-path", str(output), "--step-summary", str(step)]
        argv.extend(extra or [])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            code = gate.main(argv)
        return code, step.read_text(encoding="utf-8"), stderr.getvalue()

    def test_healthy_run_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, step, _ = self._run(tmp, summary())
        self.assertEqual(code, 0)
        self.assertIn("PASS", step)

    def test_broken_run_exits_one_and_annotates(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, step, err = self._run(tmp, summary(status="failed"))
        self.assertEqual(code, 1)
        self.assertIn("FAIL", step)
        self.assertIn("::error::", err)

    def test_absent_summary_exits_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, step, _ = self._run(tmp, None)
        self.assertEqual(code, 1)
        self.assertIn("summary.txt", step)

    def test_writes_to_github_step_summary_env_var(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "runs" / "e2e-1-1"
            output.mkdir(parents=True)
            (output / "summary.txt").write_text(summary(), encoding="utf-8")
            step = Path(tmp) / "env-step.md"
            with mock.patch.dict(
                os.environ, {"GITHUB_STEP_SUMMARY": str(step)}
            ), contextlib.redirect_stdout(io.StringIO()):
                code = gate.main(["--output-path", str(output)])
            # Assert inside the with block: step lives in the temp dir.
            self.assertEqual(code, 0)
            self.assertIn("PASS", step.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
