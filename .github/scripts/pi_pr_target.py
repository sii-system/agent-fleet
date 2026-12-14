"""Bind an unprivileged Pi request or manual canary to a live GitHub PR."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from llm_pr_review import GitHubClient  # noqa: E402


def resolve_target(
    github: GitHubClient,
    repository: str,
    event: dict,
    *,
    summary: bool,
    manual_number: str | None = None,
) -> dict | None:
    if manual_number is not None:
        if summary or not re.fullmatch(r"[1-9][0-9]*", manual_number):
            raise ValueError("manual review requires a positive PR number")
        number = int(manual_number)
    else:
        run = event["workflow_run"]
        if (
            run["event"] != "pull_request"
            or run["conclusion"] != "success"
            or run["path"] != ".github/workflows/pi-pr-request.yml"
        ):
            return None
        # A fork can change the request workflow and its title. Never trust
        # the title alone, or download artifacts produced by that workflow.
        match = re.fullmatch(
            r"Pi (opened|reopened|synchronize|ready_for_review) #([1-9][0-9]{0,9})",
            run["display_title"],
        )
        if not match or (summary and match[1] != "opened"):
            return None
        number = int(match[2])
        if run.get("pull_requests") and not any(
            pr["number"] == number for pr in run["pull_requests"]
        ):
            return None

    pull = github.get_pull(number)
    base, head = pull["base"], pull["head"]
    if (
        pull["number"] != number
        or base["repo"]["full_name"] != repository
        or not all(re.fullmatch(r"[0-9a-f]{40}", ref["sha"]) for ref in (base, head))
    ):
        raise ValueError("unexpected PR identity or revisions")
    if manual_number is not None:
        if pull["state"] != "open":
            raise ValueError("manual review requires an open PR")
    elif (
        pull["state"] != "open"
        or not head["repo"]
        or not run["head_repository"]
        or head["repo"]["id"] != run["head_repository"]["id"]
        or head["ref"] != run["head_branch"]
        or head["sha"] != run["head_sha"]
        or (summary and base["ref"] != "main")
    ):
        return None

    return {
        "pull_request": {
            "number": number,
            "head": {"sha": head["sha"]},
            "base": {"sha": base["sha"]},
        }
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("task", choices=("summary", "review"))
    args = parser.parse_args()
    event_name = os.environ["GITHUB_EVENT_NAME"]
    if event_name not in ("workflow_dispatch", "workflow_run"):
        raise ValueError("unsupported Pi event")
    repository = os.environ["GITHUB_REPOSITORY"]
    target = resolve_target(
        GitHubClient(repository, os.environ["GITHUB_TOKEN"]),
        repository,
        json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()),
        summary=args.task == "summary",
        manual_number=os.environ["INPUT_PR_NUMBER"] if event_name == "workflow_dispatch" else None,
    )
    if target is None:
        print("Skipping stale or unrelated Pi request")
        return
    with tempfile.NamedTemporaryFile(
        mode="w",
        dir=os.environ["RUNNER_TEMP"],
        prefix="pi-target-",
        delete=False,
    ) as output:
        json.dump(target, output)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as steps:
        print(f"event_path={output.name}", file=steps)
    print(f"Resolved PR #{target['pull_request']['number']}")


if __name__ == "__main__":
    main()
