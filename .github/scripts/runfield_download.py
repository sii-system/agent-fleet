"""Export selected Harbor packages or legacy Git tasks from one dataset revision."""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import tempfile
from pathlib import Path

from runfield_proxy import sanitize_proxy_env


async def retry(operation, attempts: int = 3):
    from harbor.auth.client import reset_client

    for attempt in range(attempts):
        try:
            return await operation()
        except Exception as exc:
            if attempt + 1 == attempts:
                raise
            # A failed HTTP/2 connection may be cached by the Supabase SDK.
            reset_client()
            print(f"Retrying Harbor download after {type(exc).__name__}", file=sys.stderr)
            await asyncio.sleep(2**attempt)


async def dataset_metadata(dataset):
    sanitize_proxy_env()
    from harbor.registry.client.harbor.harbor import HarborRegistryClient
    from harbor.registry.client.package import PackageDatasetClient

    registry = PackageDatasetClient() if "/" in dataset else HarborRegistryClient()
    metadata = await retry(lambda: registry.get_dataset_metadata(dataset))
    return registry, metadata


def task_name(task):
    name = task.get_name().split("/")[-1]
    if getattr(task, "name", name) != name:
        raise ValueError("invalid Harbor task path")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name):
        raise ValueError(f"unsafe task directory name {name!r}")
    return name


def select_ids(tasks, csv: str = ""):
    by_name = {task_name(task): task for task in tasks}
    if not by_name or len(by_name) != len(tasks):
        raise ValueError("empty or duplicate task names in flat Harbor export")
    if not csv:
        return tasks
    aliases = {task.get_name(): task for task in tasks}
    aliases.update(by_name)
    names = list(dict.fromkeys(part.strip() for part in csv.split(",") if part.strip()))
    for name in names:
        if name not in aliases:
            raise ValueError(f"unknown or incompatible task {name!r}")
    return list({task_name(aliases[name]): aliases[name] for name in names}.values())


async def export_tasks(registry, metadata, tasks, destination: Path, batch_size: int = 4):
    from harbor.tasks.client import TaskClient

    if not 1 <= batch_size <= 16:
        raise ValueError("batch size must be between 1 and 16")
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise ValueError("export directory must be empty")
    select_ids(tasks)
    task_dirs = {task_name(task) for task in tasks}
    for item in metadata.files:
        path = Path(item.path)
        if not path.parts or path.is_absolute() or ".." in path.parts or path.parts[0] in task_dirs:
            raise ValueError("unsafe dataset file path")

    async def download_batch(batch):
        # Harbor treats a partially extracted directory as a cache hit.
        # Retry in fresh staging and expose only fully verified batches.
        with tempfile.TemporaryDirectory(dir=destination) as tmp:
            stage = Path(tmp)
            await TaskClient().download_tasks(task_ids=batch, output_dir=stage, export=True)
            names = [task_name(task) for task in batch]
            for name in names:
                if not (stage / name / "task.toml").is_file():
                    raise ValueError(f"missing task definition for {name}")
            for name in names:
                (stage / name).rename(destination / name)

    # Legacy exports use a single sparse checkout per Git repository.
    if (
        all(getattr(task, "git_url", None) for task in tasks)
        and len({t.git_url for t in tasks}) == 1
    ):
        batch_size = len(tasks)
    for start in range(0, len(tasks), batch_size):
        batch = tasks[start : start + batch_size]
        await retry(lambda batch=batch: download_batch(batch))
        if start + len(batch) == len(tasks) or start % 100 == 0:
            print(f"Downloaded {start + len(batch)}/{len(tasks)} tasks", file=sys.stderr)
    await retry(
        lambda: registry.download_dataset_files(metadata, output_dir=destination, overwrite=True)
    )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset")
    parser.add_argument("destination", type=Path)
    parser.add_argument("--tasks", default="")
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()
    registry, metadata = await dataset_metadata(args.dataset)
    tasks = select_ids(metadata.task_ids, args.tasks)
    await export_tasks(registry, metadata, tasks, args.destination, args.batch_size)


if __name__ == "__main__":
    asyncio.run(main())
