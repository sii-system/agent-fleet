"""Local Harbor queue operations. Shell callers hold the queue lock."""

from __future__ import annotations

import argparse
import errno
import os
import signal
import sys
import time
from pathlib import Path

from harbor_monitor.artifacts import claimed_task_count, load_task_file_manifest
from harbor_runtime.artifacts import write_text_atomic


def pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def process_group_is_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def count_running_workers(queue: Path, *, clean_stale: bool = False) -> int:
    running = 0
    for current in queue.glob("worker-*.current"):
        try:
            fields = current.read_text().rstrip("\n").split("\t")
        except OSError:
            continue
        if len(fields) < 3 and fields[0]:
            running += 1  # Older workers did not publish a PID.
        elif len(fields) == 3 and fields[2].isdecimal() and pid_is_alive(int(fields[2])):
            running += 1
        elif clean_stale:
            current.unlink(missing_ok=True)
    return running + count_orphan_executions(queue)


def claim_fields(path: Path) -> tuple[str, int, int, int] | None:
    try:
        fields = path.read_text().rstrip("\n").split("\t")
    except OSError:
        return None
    if len(fields) < 4 or not fields[2].isdecimal() or not fields[3].isdecimal():
        return None
    pgid = fields[4] if len(fields) > 4 else "0"
    return fields[1], int(fields[2]), int(fields[3]), int(pgid) if pgid.isdecimal() else 0


def _process_group_members(pgid: int) -> list[Path] | None:
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    pgid_str = str(pgid)
    members: list[Path] = []
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            _, sep, rest = stat_text.rpartition(")")
            if not sep:
                continue
            fields = rest.split()
            if len(fields) >= 3 and fields[0] != "Z" and fields[2] == pgid_str:
                members.append(entry)
        except OSError:
            continue
    return members


def _process_group_matches_run(pgid: int, queue: Path, run_dir: Path | None) -> bool:
    members = _process_group_members(pgid)
    if not members:
        return False
    expected = {f"QUEUE_DIR={queue}".encode(), f"QUEUE_DIR={queue.resolve()}".encode()}
    if run_dir is not None:
        expected.add(f"OUTPUT_PATH={run_dir}".encode())
        expected.add(f"OUTPUT_PATH={run_dir.resolve()}".encode())
    for entry in members:
        try:
            env_entries = (entry / "environ").read_bytes().split(b"\x00")
        except OSError:
            continue
        if any(item in expected for item in env_entries):
            return True
    return False


def stop_claim_sessions(
    queue: Path,
    run_dir: Path | None = None,
    *,
    term_wait: float = 10.0,
    kill_wait: float = 5.0,
) -> list[int]:
    """Terminate owned task sessions registered in claims before resetting state."""
    claims = queue / "claims"
    if not claims.is_dir():
        return []
    own_pgid = os.getpgrp()
    targets: list[int] = []
    seen: set[int] = set()
    for path in sorted(claims.iterdir()):
        if not path.name.isdecimal():
            continue
        parsed = claim_fields(path)
        if parsed is None:
            continue
        _, _, _, pgid = parsed
        if pgid <= 0 or pgid == own_pgid or pgid in seen:
            continue
        seen.add(pgid)
        if process_group_is_alive(pgid) and _process_group_matches_run(pgid, queue, run_dir):
            targets.append(pgid)
    if not targets:
        return []

    def _group_running(pgid: int) -> bool:
        members = _process_group_members(pgid)
        if members is not None:
            return bool(members)
        return process_group_is_alive(pgid)

    def _signal_all(pgids: list[int], sig: int) -> None:
        for pgid in pgids:
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                pass

    def _wait_dead(pgids: list[int], timeout: float) -> list[int]:
        deadline = time.monotonic() + timeout
        alive = [pgid for pgid in pgids if _group_running(pgid)]
        while alive and time.monotonic() < deadline:
            time.sleep(0.05)
            alive = [pgid for pgid in alive if _group_running(pgid)]
        return alive

    _signal_all(targets, signal.SIGTERM)
    remaining = _wait_dead(targets, term_wait)
    if remaining:
        _signal_all(remaining, signal.SIGKILL)
        remaining = _wait_dead(remaining, kill_wait)
    return remaining


def count_orphan_executions(queue: Path) -> int:
    """Count claims whose shell is gone while its task session is still running."""
    claims = queue / "claims"
    if not claims.is_dir():
        return 0
    running = 0
    for path in claims.iterdir():
        if not path.name.isdecimal():
            continue
        parsed = claim_fields(path)
        if parsed is None:
            continue
        _, pid, _, pgid = parsed
        if not pid_is_alive(pid) and process_group_is_alive(pgid):
            running += 1
    return running


def recorded_indices(queue: Path) -> set[str]:
    indices = set()
    for filename in ("done.txt", "failed.txt"):
        with (queue / filename).open() as records:
            indices.update(line.partition("\t")[0] for line in records)
    return indices


def recover_claims(
    queue: Path, cursor: Path, attempts: int,
) -> tuple[int, list[tuple[str, str, int]]]:
    claims = queue / "claims"
    claims.mkdir(exist_ok=True)
    # Runs started with a separate reclaim list may still have pending retries.
    reclaim = queue / "reclaim.txt"
    if reclaim.exists():
        for line in reclaim.read_text().splitlines():
            index, name, attempt = line.split("\t")
            path = claims / str(int(index))
            if not path.exists():
                write_text_atomic(path, f"{index}\t{name}\t0\t{attempt}\n")
        reclaim.unlink()

    paths = [path for path in claims.iterdir() if path.name.isdecimal()]
    next_index = int(cursor.read_text()) if cursor.exists() else 1
    # A worker may die between recording its claim and advancing the cursor.
    if paths:
        after_claims = max(int(path.name) for path in paths) + 1
        if after_claims > next_index:
            write_text_atomic(cursor, f"{after_claims}\n")
            next_index = after_claims

    retry = []
    terminal = None
    for path in paths:
        index = path.name
        parsed = claim_fields(path)
        if parsed is None:
            continue
        name, pid, attempt, pgid = parsed
        # The shell can die while the session it started is still executing.
        if pid_is_alive(pid) or process_group_is_alive(pgid):
            continue
        if terminal is None:
            terminal = recorded_indices(queue)
        if index not in terminal:
            if int(attempt) < attempts:
                retry.append((index, name, int(attempt) + 1))
                continue
            with (queue / "failed.txt").open("a") as failed:
                failed.write(f"{index}\t{name}\tworker-lost\tWorkerLost\n")
        path.unlink()
    return next_index, retry


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("observe")
    commands.add_parser("stop-claims")
    pick = commands.add_parser("pick")
    release = commands.add_parser("release")
    attach = commands.add_parser("attach")
    for command in (pick, release):
        command.add_argument("pid", type=int)
        command.add_argument("worker")
    release.add_argument("index", type=int)
    attach.add_argument("pid", type=int)
    attach.add_argument("index", type=int)
    attach.add_argument("pgid", type=int)
    args = parser.parse_args()
    queue = Path(os.environ["QUEUE_DIR"])
    if args.command == "stop-claims":
        run_dir = Path(os.environ["OUTPUT_PATH"]) if os.environ.get("OUTPUT_PATH") else None
        alive = stop_claim_sessions(queue, run_dir)
        if alive:
            print(f"[ERROR] owned task session(s) still running: {alive}", file=sys.stderr)
            raise SystemExit(1)
        return
    if args.command == "attach":
        path = queue / "claims" / str(args.index)
        parsed = claim_fields(path) if path.exists() else None
        if parsed is not None and parsed[1] == args.pid:
            name, _, attempt, _ = parsed
            body = f"{args.index}\t{name}\t{args.pid}\t{attempt}\t{args.pgid}\n"
            write_text_atomic(path, body)
        return
    if args.command == "release":
        path = queue / "claims" / str(args.index)
        if path.exists() and path.read_text().split("\t")[2] == str(args.pid):
            path.unlink()
            current = queue / f"worker-{args.worker}.current"
            if current.exists() and current.read_text().partition("\t")[0] == str(args.index):
                current.unlink()
        return

    cursor = Path(os.environ["NEXT_INDEX_FILE"])
    limit = os.environ.get("HARBOR_QUEUE_CLAIM_ATTEMPTS", "2")
    attempts = int(limit) if limit.isdecimal() and int(limit) > 0 else 2
    next_index, retry = recover_claims(queue, cursor, attempts)
    manifest = load_task_file_manifest(Path(os.environ["TASK_FILE"]))
    if args.command == "observe":
        running = count_running_workers(queue, clean_stale=True)
        print(len(manifest), claimed_task_count(manifest, next_index), running)
        return

    if retry:
        index, name, attempt = min(retry, key=lambda row: int(row[0]))
    else:
        for index, name in manifest.items():
            if int(index) >= next_index:
                break
        else:
            return
        attempt = 1

    claim = queue / "claims" / index
    write_text_atomic(claim, f"{index}\t{name}\t{args.pid}\t{attempt}\n")
    if int(index) >= next_index:
        write_text_atomic(cursor, f"{int(index) + 1}\n")
    current = queue / f"worker-{args.worker}.current"
    write_text_atomic(current, f"{index}\t{name}\t{args.pid}\n")
    print(f"{index}\t{name}")


if __name__ == "__main__":
    main()
