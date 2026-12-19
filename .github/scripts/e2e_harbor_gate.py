#!/usr/bin/env python3
"""Decide whether a Harbor e2e run proves the fleet still works.

Docker uses the registry aggregate. Runfield materializes the dataset locally
and runs one task per worker job. Its monitor reports queue totals, and workers
record each final reward or exception in done.txt, or missing results in failed.txt.

Errored and cancelled trials mean the harness broke. Completed trials carrying
reward 0 are model outcomes and must not fail CI.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter
from pathlib import Path

DEFAULT_MAX_HARNESS_FAILURE_RATIO = 0.10
_MAX_RESULT_BYTES = 1 << 20

# Fields sit at column 0 with no space before the colon. Section headings in the
# same file ("reward counts:", "Harbor stats:", "result paths:") contain a space
# and so cannot be mistaken for fields.
_FIELD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):[ \t]*(.*)$")
_REWARD = re.compile(r"^[ \t]+reward=(\S+):[ \t]*(\d+)$")


def parse_summary(text: str) -> dict[str, str]:
    """Collect column-0 `key: value` fields, first occurrence winning."""
    fields: dict[str, str] = {}
    for line in text.splitlines():
        match = _FIELD.match(line)
        if match and match.group(1) not in fields:
            fields[match.group(1)] = match.group(2).strip()
    return fields


def parse_reward_counts(text: str) -> dict[str, int]:
    """Read the indented `reward=<value>: <count>` histogram."""
    counts: dict[str, int] = {}
    for line in text.splitlines():
        match = _REWARD.match(line)
        if match:
            counts[match.group(1)] = int(match.group(2))
    return counts


def int_field(fields: dict[str, str], name: str) -> int | None:
    raw = fields.get(name)
    if raw is None or not raw.lstrip("-").isdigit():
        return None
    return int(raw)


class Verdict:
    def __init__(self, passed: bool, reasons: list[str], stats: dict):
        self.passed = passed
        self.reasons = reasons
        self.stats = stats


def _has_multimetric_rewards(result_path: str, run_root: Path) -> bool:
    """Accept multi-metric verifier rewards when done.txt has no scalar reward."""
    if not result_path:
        return False
    try:
        candidate = Path(result_path).resolve()
        if (
            not candidate.is_relative_to(run_root)
            or not candidate.is_file()
            or candidate.stat().st_size > _MAX_RESULT_BYTES
        ):
            return False
        payload = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict) or payload.get("exception_info"):
        return False
    verifier = payload.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
    return (
        isinstance(rewards, dict)
        and bool(rewards)
        and all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            for value in rewards.values()
        )
    )


def queue_results(fields: dict[str, str], queue: Path) -> dict[str, int]:
    """Validate terminal records against the final monitor snapshot."""
    run_root = queue.parent.parent.resolve()
    tasks = (run_root / "tasks.txt").read_text(encoding="utf-8").splitlines()
    total = len(tasks)
    if (not fields.get("finished_at") or fields.get("AGENT") != queue.name
            or int_field(fields, "total") != total or int_field(fields, "claimed") != total
            or int_field(fields, "remaining") != 0 or int_field(fields, "running") != 0):
        raise ValueError("incomplete worker queue summary")

    seen = set()
    rewards = Counter()
    errors = cancelled = 0
    for kind in ("done", "failed"):
        rows = (queue / f"{kind}.txt").read_text(encoding="utf-8").splitlines()
        if len(rows) != int_field(fields, kind):
            raise ValueError(f"queue {kind} count differs from summary")
        for row in rows:
            parts = row.split("\t")
            if len(parts) < (5 if kind == "done" else 3):
                raise ValueError(f"malformed {kind} record")
            index = int(parts[0])
            if index in seen or not 1 <= index <= total or tasks[index - 1] != parts[1]:
                raise ValueError("duplicate or unexpected queue task")
            seen.add(index)
            if kind == "failed" or parts[3]:
                errors += 1
                if kind == "done" and parts[3] == "CancelledError":
                    cancelled += 1
            elif not parts[2]:
                if not _has_multimetric_rewards(parts[4], run_root):
                    errors += 1
            else:
                reward = float(parts[2])
                if not math.isfinite(reward):
                    raise ValueError("invalid worker reward")
                rewards[str(reward)] += 1

    fields.update(status="complete", completed=str(len(seen)), errored=str(errors),
                  cancelled=str(cancelled))
    if rewards:
        score = sum(float(value) * count for value, count in rewards.items())
        fields["mean_reward"] = f"{score / sum(rewards.values()):.4f}"
    return dict(rewards)


def evaluate(
    summary_text: str | None,
    max_harness_failure_ratio: float = DEFAULT_MAX_HARNESS_FAILURE_RATIO,
    harbor_status: int = 0,
    expected_trials: int | None = None,
    queue: Path | None = None,
) -> Verdict:
    stats: dict = {}
    reasons: list[str] = []

    if summary_text is None:
        reasons.append(
            "summary.txt is missing: the run never wrote a final report"
        )
        return Verdict(False, reasons, stats)

    fields = parse_summary(summary_text)
    stats["rewards"] = queue_results(fields, queue) if queue else parse_reward_counts(summary_text)
    stats["status"] = fields.get("status", "<absent>")
    stats["mean_reward"] = fields.get("mean_reward", "unavailable")

    if stats["status"] != "complete":
        detail = fields.get("failure_reason") or "no failure_reason recorded"
        reasons.append(
            f"Harbor status is {stats['status']!r}, not 'complete': {detail}"
        )

    # Only the registry runner has a single Harbor process exit code.
    if queue:
        stats["harbor_exit_code"] = "per worker"
    else:
        exit_code = int_field(fields, "harbor_exit_code")
        stats["harbor_exit_code"] = exit_code
        if exit_code is None:
            reasons.append("summary.txt has no numeric harbor_exit_code")
        elif exit_code != 0:
            reasons.append(f"Harbor exited with code {exit_code}")

    # Independent of Harbor's own code: catches the shell or zellij dying after
    # the summary was written.
    if harbor_status != 0:
        reasons.append(
            f"the benchmark shell exited with status {harbor_status}"
        )

    total = int_field(fields, "total")
    if total is None:
        reasons.append(
            "summary.txt has no trial totals: Harbor produced no aggregate result"
        )
        return Verdict(False, reasons, stats)

    completed = int_field(fields, "completed") or 0
    errored = int_field(fields, "errored") or 0
    cancelled = int_field(fields, "cancelled") or 0
    retries = "unavailable" if queue else (int_field(fields, "retries") or 0)
    # Pinned Harbor 0.18.0 JobStats.increment counts every terminal result as completed,
    # including exceptions. Retrying removes the previous result from the final
    # stats; n_retries must not be subtracted from the remaining errors.
    # CancelledError is also an errored result, so avoid counting it twice.
    unresolved = max(0, total - completed) + max(errored, cancelled)
    stats.update(
        {
            "total": total,
            "completed": completed,
            "errored": errored,
            "cancelled": cancelled,
            "retries": retries,
            "unresolved": unresolved,
        }
    )

    if total == 0:
        reasons.append(
            "no trials ran: check the taskset and --task selection"
        )
        return Verdict(False, reasons, stats)

    if expected_trials is not None and total != expected_trials:
        reasons.append(
            f"expected {expected_trials} trials but Harbor ran {total}: "
            "task selection did not reach the benchmark"
        )

    # Completed already includes terminal errors and cancellations. Adding them
    # again would hide missing results within the harness-failure allowance.
    if completed < total:
        reasons.append(
            f"trials unaccounted for: {completed} of {total} recorded"
        )

    # Expressed as a count, not a rounded percentage. At the default tolerance
    # the smallest failing count on 89 trials is 9, and 9/89 rounds to 10%, so a
    # percentage would render as "10% exceeds tolerance 10%".
    allowed = int(max_harness_failure_ratio * total)
    stats["unresolved_allowed"] = allowed
    if unresolved > allowed:
        reasons.append(
            f"{unresolved} of {total} trials failed or never completed, exceeding the "
            f"allowance of {allowed} ({errored} errored, {cancelled} cancelled, "
            f"retries: {retries})"
        )

    return Verdict(not reasons, reasons, stats)


def render_summary(verdict: Verdict) -> str:
    stats = verdict.stats
    lines = [
        f"## Harbor e2e validation: {'PASS' if verdict.passed else 'FAIL'}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Harbor status | {stats.get('status', '<absent>')} |",
        f"| Harbor exit code | {stats.get('harbor_exit_code', '<absent>')} |",
        f"| Trials | {stats.get('total', 0)} |",
        f"| Completed | {stats.get('completed', 0)} |",
        f"| Errored | {stats.get('errored', 0)} |",
        f"| Cancelled | {stats.get('cancelled', 0)} |",
        f"| Retries | {stats.get('retries', 0)} |",
        (
            "| Failed or incomplete (allowed) | "
            f"{stats.get('unresolved', 0)} "
            f"({stats.get('unresolved_allowed', 0)}) |"
        ),
        f"| Mean reward | {stats.get('mean_reward', 'unavailable')} |",
        "",
    ]

    rewards = stats.get("rewards") or {}
    if rewards:
        lines.append("Reward distribution:")
        lines.append("")
        lines.extend(
            f"- `reward={reward}`: {count}"
            for reward, count in sorted(rewards.items())
        )
        lines.append("")

    if verdict.passed:
        lines.append(
            "Pipeline healthy. Unsolved trials are a model signal and do not "
            "fail this job."
        )
    else:
        lines.append("### Why this failed")
        lines.append("")
        lines.extend(f"- {reason}" for reason in verdict.reasons)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue-agent", choices=("", "claude-code", "opencode"), default="")
    parser.add_argument("--output-path", required=True, type=Path)
    parser.add_argument("--harbor-status", default=0, type=int)
    parser.add_argument(
        "--max-harness-failure-ratio",
        default=DEFAULT_MAX_HARNESS_FAILURE_RATIO,
        type=float,
    )
    parser.add_argument("--step-summary", default=None, type=Path)
    parser.add_argument(
        "--expected-trials",
        default="",
        help="Reject a summary whose trial total differs; empty skips the check",
    )
    args = parser.parse_args(argv)

    try:
        expected_trials = (
            int(args.expected_trials) if args.expected_trials.strip() else None
        )
        try:
            summary_text = (args.output_path / "summary.txt").read_text(
                encoding="utf-8"
            )
        except FileNotFoundError:
            summary_text = None
        verdict = evaluate(
            summary_text,
            args.max_harness_failure_ratio,
            args.harbor_status,
            expected_trials,
            queue=args.output_path / "queue" / args.queue_agent if args.queue_agent else None,
        )
    except (ValueError, OSError) as error:
        print(f"::error::unreadable Harbor summary: {error}", file=sys.stderr)
        return 1

    rendered = render_summary(verdict)
    print(rendered)

    destination = args.step_summary
    if destination is None and os.environ.get("GITHUB_STEP_SUMMARY"):
        destination = Path(os.environ["GITHUB_STEP_SUMMARY"])
    if destination:
        with open(destination, "a", encoding="utf-8") as handle:
            handle.write(rendered)

    for reason in verdict.reasons:
        print(f"::error::{reason}", file=sys.stderr)
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
