#!/usr/bin/env python3
"""Portable guest workspace checkpointer for Layer 3 RL handover continuity.

Invoked inside a sandbox via ``exec`` at a quiescent turn boundary to capture
or restore workspace + agent-session file deltas against a pinned baseline.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any


def sha256_path(path: Path) -> str:
    with path.open("rb") as stream:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
        return checksum.hexdigest()


def validate_link(path: Path, target: str, root: Path) -> None:
    if not (path.parent / target).resolve().is_relative_to(root):
        raise ValueError(f"external workspace link: {path}")


def snapshot(
    roots: dict[str, Path],
    previous: dict[str, Any] | None = None,
    cache: dict[str, list[int]] | None = None,
) -> tuple[dict[str, Any], dict[str, list[int]], dict[str, str]]:
    tree: dict[str, Any] = {}
    stats: dict[str, list[int]] = {}
    ignored: dict[str, str] = {}
    previous = previous or {}
    cache = cache or {}

    def visit(path: Path, name: str, root: Path, inodes: dict[tuple[int, int], str]) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path == root:
                raise
            return  # Transient entry vanished between readdir and lstat.
        mode = info.st_mode
        perm = stat.S_IMODE(mode)
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            validate_link(path, target, root)
            tree[name] = ["link", perm, target]
        elif stat.S_ISREG(mode):
            inode = (info.st_dev, info.st_ino)
            if info.st_nlink > 1 and inode in inodes:
                tree[name] = ["hardlink", perm, inodes[inode]]
                return
            if info.st_nlink > 1:
                inodes[inode] = name
            stamp = [info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size, mode]
            old = previous.get(name)
            if cache.get(name) == stamp and old and old[:2] == ["file", perm]:
                checksum = old[2]
            else:
                checksum = sha256_path(path)
            stats[name] = stamp
            tree[name] = ["file", perm, checksum]
        elif stat.S_ISDIR(mode):
            tree[name] = ["dir", perm]
            for child in sorted(path.iterdir()):
                visit(child, f"{name}/{child.name}", root, inodes)
        elif stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
            ignored[name] = "fifo" if stat.S_ISFIFO(mode) else "socket"
        else:
            raise ValueError(f"unsupported workspace object: {name}")

    for name, root in sorted(roots.items()):
        if root.is_symlink() or not root.is_dir():
            raise ValueError(f"missing or linked root: {name}")
        # Scope hardlink tracking per root to avoid cross-device os.link errors on restore.
        visit(root, name, root.resolve(), {})
    return tree, stats, ignored


def scan(roots: dict[str, Path]) -> dict[str, Any]:
    return snapshot(roots)[0]


def location(roots: dict[str, Path], name: str) -> Path:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or str(path) != name:
        raise ValueError(f"invalid archive member: {name}")
    root_name, *tail = path.parts
    resolved = roots[root_name]
    for part in tail:
        if resolved.is_symlink():
            raise ValueError(f"linked parent: {resolved}")
        resolved = resolved / part
    return resolved


def main(action: str, raw_roots: str, stage_arg: str) -> None:
    roots = {name: Path(path) for name, path in json.loads(raw_roots).items()}
    stage = Path(stage_arg)
    # Match Git's racy-index rule: never cache entries modified in the current clock second.
    marker = stage / "scan-start"
    marker.touch()
    clock = marker.stat()
    base_path = stage / "base.json"
    base = {} if action == "baseline" else json.loads(base_path.read_text(encoding="utf-8"))
    cache_path = stage / "stats.json"
    current, stats, ignored = snapshot(
        roots,
        base,
        json.loads(cache_path.read_bytes()) if action == "capture" and cache_path.exists() else None,
    )
    stats = {
        name: stamp
        for name, stamp in stats.items()
        if stamp[0] == clock.st_dev and stamp[2] // 10**9 < clock.st_mtime_ns // 10**9
    }
    if action == "baseline":
        cache_path.write_text(json.dumps(stats), encoding="utf-8")
        base_path.write_text(json.dumps(current), encoding="utf-8")
        return
    if action == "capture":
        with (
            (stage / "delta.tar.gz").open("wb") as raw,
            gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w", dereference=False) as archive,
        ):
            for name, value in current.items():
                if value != base.get(name) and value[0] == "file":
                    target = location(roots, name)
                    with target.open("rb") as stream:
                        info = tarfile.TarInfo(name)
                        info.size = target.stat().st_size
                        archive.addfile(info, stream)
        if current != snapshot(roots, current, stats)[0]:
            raise ValueError("workspace moved during capture")
        (stage / "tree.json").write_text(
            json.dumps({"entries": current, "ignored": ignored}),
            encoding="utf-8",
        )
        git = (
            subprocess.run(
                [
                    "git",
                    "--no-optional-locks",
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--binary",
                    "HEAD",
                ],
                cwd=roots["workspace"],
                check=False,
                capture_output=True,
            )
            if shutil.which("git")
            else None
        )
        (stage / "workspace.diff").write_bytes(git.stdout if git and git.returncode == 0 else b"")
        return
    if action != "restore" or current != base:
        raise ValueError("fresh workspace does not match pinned baseline")
    goal_raw = json.loads((stage / "tree.json").read_text(encoding="utf-8"))
    goal = goal_raw.get("entries", goal_raw)
    # Temporarily relax read-only directory modes before modifying children.
    for name, value in base.items():
        if value[0] == "dir" and value[1] & 0o700 != 0o700:
            location(roots, name).chmod(value[1] | 0o700)
    for name in ignored:
        parent = goal.get(str(PurePosixPath(name).parent))
        if name in goal or not parent or parent[0] != "dir":
            location(roots, name).unlink()
    for name in sorted(base, key=lambda item: -item.count("/")):
        if name not in goal or base[name][0] != goal[name][0]:
            target = location(roots, name)
            target.rmdir() if base[name][0] == "dir" else target.unlink()
    needed = {name for name, val in goal.items() if val[0] == "file" and base.get(name) != val}
    with tarfile.open(stage / "delta.tar.gz", "r:gz") as archive:
        members = archive.getmembers()
        if (
            len(members) != len(needed)
            or {m.name for m in members} != needed
            or any(not m.isfile() for m in members)
        ):
            raise ValueError("archive inventory mismatch")
        for name, value in sorted(goal.items(), key=lambda pair: pair[0].count("/")):
            if value == base.get(name) or value[0] == "hardlink":
                continue
            target = location(roots, name)
            if value[0] == "dir":
                target.mkdir(mode=0o700, exist_ok=True)
            elif value[0] == "link":
                target.unlink(missing_ok=True)
                validate_link(target, value[2], roots[name.split("/")[0]].resolve())
                target.symlink_to(value[2])
            elif value[0] == "file":
                target.unlink(missing_ok=True)
                extracted = archive.extractfile(name)
                if extracted is None:
                    raise ValueError(f"missing archive member: {name}")
                with extracted, target.open("xb") as dst:
                    shutil.copyfileobj(extracted, dst)
                target.chmod(value[1])
            else:
                raise ValueError(f"invalid file type: {value[0]}")
    for name, value in goal.items():
        if value[0] == "hardlink":
            if goal[value[2]][0] != "file":
                raise ValueError(f"invalid hardlink target: {value[2]}")
            link_path, target_path = location(roots, name), location(roots, value[2])
            if not link_path.exists() or not link_path.samefile(target_path):
                link_path.unlink(missing_ok=True)
                os.link(target_path, link_path)
    for name in sorted(goal, key=lambda item: -item.count("/")):
        if goal[name][0] == "dir":
            location(roots, name).chmod(goal[name][1])
    if scan(roots) != goal:
        raise ValueError("restored workspace hash mismatch")


if __name__ == "__main__":
    main(*sys.argv[1:4])
