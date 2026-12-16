"""Select and materialize the same Runfield-compatible tasks for build and launch."""

from __future__ import annotations

import argparse
import os
import random
import re
import shutil
import sys
from pathlib import Path

import tomllib
from harbor_nightly_select import local_task_names, registry_gpu_task_refs
from runfield_download import (
    dataset_metadata,
    export_tasks,
    retry,
    select_ids,
    task_name,
)
from runfield_proxy import sanitize_proxy_env
from runfield_registry_project import NIGHTLY_PROJECT, validate_project

ROOT = Path(__file__).resolve().parents[2]

LEGACY = {"seta": "seta-env", "sweverify": "swebench-verified"}
DEFAULT_SAMPLE = 10
# These verifiers need models or credentials the nightly gateway cannot supply.
# Explicit dispatches still validate backend compatibility.
REPLAY_ONLY = {
    "harveyai/lab",  # Pinned Claude Sonnet 4.6 judge.
    "snorkel-ai/senior-swe-bench-v2026.06",  # Separate provider or Portkey credentials.
    "abundant/swe-marathon",  # Some CPU tasks require Claude Opus 4.7.
    "orca-bench/orca-bench",  # GPT-5.4 judge and OpenAI credentials.
}
DOCKER_ONLY = {
    "datacurve/deep-swe": "starts offline and cannot reach the model gateway",
    "datacurve/deep-swe-1-1": "requires phase-specific no-network enforcement",
    "sierra-research/tau3-bench": "requires the tau3-runtime sidecar",
    "android-bench/android-bench": "requires /dev/kvm and host mounts",
    "orca-bench/orca-bench": "requires privileged access to the Docker socket",
}
# Legacy Git metadata has no task file index. Check the export too, in case
# a newer SETA revision adds another Compose task.
SETA_COMPOSE = {"890", "892", "973", "1133", "1198"}


def benchmarks():
    catalog = ROOT / ".github/harbor-nightly-benchmarks.txt"
    result = []
    for line in catalog.read_text().splitlines():
        name = line.partition("#")[0].strip()
        if not name:
            continue
        if name in result or "terminal-bench" in name.lower():
            raise ValueError(f"invalid or duplicate nightly benchmark: {name}")
        result.append(name)
    return result


def smith_root():
    return Path(os.getenv("SMITH_DATASET_PATH") or "/workspace/harbor/datasets/swesmith").resolve()


def compatible(task):
    if any((task / "environment" / f"docker-compose.{ext}").exists() for ext in ("yaml", "yml")):
        return False
    config = tomllib.loads((task / "task.toml").read_text()).get("environment", {})
    return not config.get("gpus") and not config.get("tpu")


def choose(names, tasks, sample, randomize=False):
    if tasks:
        selected = list(dict.fromkeys(part.strip() for part in tasks.split(",")))
        missing = set(selected) - set(names)
        if missing:
            raise ValueError(f"unknown or incompatible tasks: {sorted(missing)}")
        return selected
    if not names:
        raise ValueError("no compatible CPU tasks available for Runfield")
    if randomize:
        return random.SystemRandom().sample(names, min(sample, len(names)))
    return sorted(names)[:sample]


async def materialize(
    benchmark,
    output,
    *,
    tasks="",
    sample=DEFAULT_SAMPLE,
    randomize=False,
    batch_size=4,
    project=NIGHTLY_PROJECT,
):
    validate_project(project)
    if not 1 <= sample <= 20 or len(tasks.split(",")) > 20:
        raise ValueError("nightly selection requires 1 to 20 tasks")
    if benchmark in DOCKER_ONLY:
        raise ValueError(f"{benchmark} {DOCKER_ONLY[benchmark]}. Use backend=docker")

    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
        if any(output.iterdir()):
            raise ValueError("materialization directory must be empty")
        dataset = output / "dataset"

    local = local_task_names(ROOT, benchmark)
    if benchmark == "smith":
        root = smith_root()
        if not root.is_dir():
            raise ValueError(f"SMITH_DATASET_PATH unavailable: {root}")
        candidates = choose(local, tasks, None)
        if randomize and not tasks:
            random.SystemRandom().shuffle(candidates)
        names = []
        for name in candidates:
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name):
                raise ValueError(f"unsafe Smith task name {name!r}")
            task = root / name
            if (task / "task.toml").is_file() and compatible(task):
                names.append(name)
                if not tasks and len(names) == sample:
                    break
        if tasks:
            names = choose(names, tasks, None)
        if not names:
            raise ValueError(f"no compatible Smith tasks under {root}")
        if output is not None:
            dataset.mkdir()
            for name in names:
                # The trial runner need not have the build host's Smith mount.
                shutil.copytree(root / name, dataset / name, symlinks=True)
    else:
        registry, metadata = await dataset_metadata(LEGACY.get(benchmark, benchmark))
        if local is not None:
            allowed = set(local)
            if benchmark == "seta":
                allowed -= SETA_COMPOSE
            eligible = [t for t in metadata.task_ids if task_name(t) in allowed]
        else:
            excluded = await retry(
                lambda: registry_gpu_task_refs(metadata.dataset_version_id, exclude_compose=True)
            )
            eligible = [t for t in metadata.task_ids if t.ref not in excluded]
        if len(eligible) != len(metadata.task_ids):
            print(
                f"{benchmark}: excluded {len(metadata.task_ids) - len(eligible)} tasks",
                file=sys.stderr,
            )
        eligible = select_ids(eligible, tasks)
        by_name = {task_name(t): t for t in eligible}
        names = list(by_name)
        if not tasks:
            names = choose(names, "", sample, randomize)
        if output is not None:
            await export_tasks(registry, metadata, [by_name[n] for n in names], dataset, batch_size)
            for name in names:
                if not compatible(dataset / name):
                    raise ValueError(
                        f"{name} requires Compose or an accelerator. Use backend=docker"
                    )

    if output is not None:
        (output / "tasks.txt").write_text("".join(f"{name}\n" for name in names))
        (output / "project").write_text(project + "\n")
    print(f"{benchmark} -> {project}: {len(names)} tasks ({','.join(names[:20])})", file=sys.stderr)
    return names


def main(argv=None):
    sanitize_proxy_env()
    catalog = benchmarks()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="list random benchmark candidates")
    parser.add_argument("--backend", choices=("runfield", "docker"), default="runfield")
    parser.add_argument("--include-replay", action="store_true", help="include explicit-only benchmarks")
    args = parser.parse_args(argv)
    if not args.list:
        parser.error("--list is required")
    for name in catalog:
        if name in REPLAY_ONLY and not args.include_replay:
            continue
        if args.backend == "runfield" and name in DOCKER_ONLY:
            continue
        if name == "smith" and not smith_root().is_dir():
            continue
        print(name)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
