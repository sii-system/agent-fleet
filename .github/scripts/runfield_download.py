"""Export selected Terminal-Bench package tasks from one Harbor dataset revision."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from importlib.util import find_spec
from pathlib import Path


def _sanitize_socks_proxy() -> None:
    """Drop inherited SOCKS ALL_PROXY when HTTP(S) proxy is set or socksio is absent."""
    socks_keys = [
        key for key in ("ALL_PROXY", "all_proxy")
        if os.getenv(key, "").strip().lower().startswith("socks")
    ]
    if not socks_keys:
        return
    has_http_proxy = any(os.getenv(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"))
    if has_http_proxy or find_spec("socksio") is None:
        for key in socks_keys:
            del os.environ[key]


async def _retry(operation, attempts: int = 3):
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


def _select_tasks(tasks, csv: str = ""):
    if not csv:
        return tasks
    by_name = {task.get_name().split("/")[-1]: task for task in tasks}
    aliases = {**{task.get_name(): task for task in tasks}, **by_name}
    selected = []
    for name in dict.fromkeys(part.strip() for part in csv.split(",") if part.strip()):
        if name not in aliases:
            raise ValueError(f"unknown task {name!r}")
        selected.append(aliases[name])
    return selected


async def export_tasks(registry, metadata, tasks, destination: Path, batch_size: int = 4):
    from harbor.tasks.client import TaskClient

    destination.mkdir(parents=True, exist_ok=True)

    async def download_batch(batch):
        # Harbor treats a partially extracted directory as a cache hit.
        # Stage in a fresh temporary directory and move only verified tasks.
        with tempfile.TemporaryDirectory(dir=destination) as tmp:
            stage = Path(tmp)
            await TaskClient().download_tasks(task_ids=batch, output_dir=stage, export=True)
            names = [task.get_name().split("/")[-1] for task in batch]
            for name in names:
                if not (stage / name / "task.toml").is_file():
                    raise ValueError(f"missing task definition for {name}")
            for name in names:
                (stage / name).rename(destination / name)

    for start in range(0, len(tasks), batch_size):
        batch = tasks[start : start + batch_size]
        await _retry(lambda batch=batch: download_batch(batch))
        if start + len(batch) == len(tasks) or start % 100 == 0:
            print(f"Downloaded {start + len(batch)}/{len(tasks)} tasks", file=sys.stderr)
    await _retry(lambda: registry.download_dataset_files(metadata, output_dir=destination, overwrite=True))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset")
    parser.add_argument("destination", type=Path)
    parser.add_argument("--tasks", default="")
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()
    _sanitize_socks_proxy()
    from harbor.registry.client.package import PackageDatasetClient

    registry = PackageDatasetClient()
    metadata = await _retry(lambda: registry.get_dataset_metadata(args.dataset))
    tasks = _select_tasks(metadata.task_ids, args.tasks)
    await export_tasks(registry, metadata, tasks, args.destination, args.batch_size)


if __name__ == "__main__":
    asyncio.run(main())
