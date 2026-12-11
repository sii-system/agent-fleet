#!/usr/bin/env python3
"""Layer 3 turn-level sandbox workspace + session checkpointing and handover barrier.

Provides portable, crash-consistent checkpointing for long GPU handovers when
sandbox providers (e.g., YiCloud OpenSandbox v1) do not expose native container
pause/snapshot APIs.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
PARTS = ("base.json", "tree.json", "workspace.diff", "delta.tar.gz", "prefix.json")


def encoded_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
        return checksum.hexdigest()


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_dir(path: Path) -> Path:
    path = Path(path)
    if not path.is_dir():
        ensure_dir(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
        sync_dir(path.parent)
    return path


def atomic_bytes(path: Path, data: bytes) -> None:
    ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def atomic_json(path: Path, value: Any) -> None:
    atomic_bytes(path, encoded_json(value) + b"\n")


def read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def validate_identifier(value: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"invalid identifier: {value!r}")
    return value


def latency_distribution(values: list[float]) -> dict[str, float | int | None]:
    ordered = sorted(values)
    return {
        "count": len(ordered),
        **{
            f"p{q}": ordered[math.ceil(len(ordered) * q / 100) - 1] if ordered else None
            for q in (50, 95, 99)
        },
    }


class AgentSessionStore:
    """Crash-consistent turn-boundary agent session state (messages, counters, optional shell)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def save(
        self,
        *,
        trial_id: str,
        policy_checkpoint_digest: str,
        next_turn: int,
        messages: list[Any],
        shell_files: dict[str, bytes] | None = None,
        **counters: Any,
    ) -> None:
        validate_identifier(trial_id)
        if not SHA256_RE.fullmatch(policy_checkpoint_digest):
            raise ValueError("policy_checkpoint_digest must be a 64-char hex SHA-256")
        if isinstance(next_turn, bool) or next_turn < 0:
            raise ValueError("next_turn must be a non-negative integer")
        payload: dict[str, Any] = {
            "trial_id": trial_id,
            "policy_checkpoint_digest": policy_checkpoint_digest,
            "next_turn": next_turn,
            "messages": messages,
            "counters": counters,
        }
        if shell_files is not None:
            payload["shell"] = {
                key: base64.b64encode(raw).decode("ascii")
                for key, raw in shell_files.items()
            }
        atomic_json(self.path, payload)

    def restore(self, ticket: dict[str, Any]) -> dict[str, Any]:
        state = read_json(self.path)
        for key in ("trial_id", "policy_checkpoint_digest", "next_turn"):
            if ticket.get(key) != state.get(key):
                raise ValueError(f"restored session differs from checkpoint ticket on {key}")
        if "shell" in state:
            state["shell_bytes"] = {
                key: base64.b64decode(val, validate=True)
                for key, val in state["shell"].items()
            }
        return state


def build_claude_resume_args(session_uuid: str, workspace_dir: str) -> list[str]:
    """Validate a Claude Code session UUID and build its Layer 3 resume argv."""
    normalized = session_uuid.strip().lower()
    if not UUID_RE.fullmatch(normalized):
        raise ValueError(f"invalid Claude Code session UUID: {session_uuid!r}")
    ws = Path(workspace_dir)
    if not ws.is_absolute() or ".." in ws.parts:
        raise ValueError(f"workspace_dir must be a clean absolute path: {workspace_dir!r}")
    return ["claude", "--resume", normalized]


class WorkspaceCheckpointer:
    """Sealed content-addressed workspace + prefix checkpointer for one trial."""

    def __init__(
        self,
        job_root: Path,
        trial_id: str,
        image: str,
        roots: dict[str, str],
        *,
        baseline_key: str | None = None,
    ) -> None:
        self.job_root = Path(job_root)
        self.trial = validate_identifier(trial_id)
        if not re.search(r"@sha256:[0-9a-f]{64}\Z", image):
            raise ValueError("immutable @sha256 image reference required")
        self.image = image
        if set(roots) != {"workspace", "session"}:
            raise ValueError("roots must declare exactly 'workspace' and 'session'")
        paths = [Path(p) for p in roots.values()]
        if (
            any(not p.is_absolute() or p == Path("/") or ".." in p.parts for p in paths)
            or paths[0].is_relative_to(paths[1])
            or paths[1].is_relative_to(paths[0])
        ):
            raise ValueError("roots must be absolute, non-root, and disjoint")
        self.roots = dict(roots)
        self.root = ensure_dir(self.job_root / "checkpoints" / self.trial)
        self.blobs = ensure_dir(self.job_root / "blobs")
        self.cache = ensure_dir(
            self.job_root
            / "baselines"
            / image.rsplit(":", 1)[1]
            / sha256_bytes(encoded_json([self.roots, baseline_key]))
        )
        self.base = self.root / "baseline.json"
        if not self.base.exists():
            self.base = self.cache / "baseline.json"
        self._baseline_seen = False

    @contextlib.contextmanager
    def _stage(self, guest: Any) -> Iterator[str]:
        if guest.image != self.image:
            raise ValueError("task image mismatch")
        stage = "/tmp/rc-stage-" + uuid.uuid4().hex
        guest.run(f"mkdir -m 700 {stage}")
        try:
            guest.upload(Path(__file__).with_name("guest_workspace.py"), f"{stage}/worker.py")
            yield stage
        finally:
            guest.run(f"rm -rf -- {stage}")

    def _run_worker(self, guest: Any, stage: str, action: str) -> None:
        guest.run(
            shlex.join(["python3", f"{stage}/worker.py", action, json.dumps(self.roots), stage])
        )

    def baseline(self, guest: Any) -> None:
        if guest.image != self.image:
            raise ValueError("task image mismatch")
        with (self.cache / "scan.lock").open("a", encoding="utf-8") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            if self.base.exists() and self.base.parent == self.cache and not self._baseline_seen:
                self._baseline_seen = True
                return
            with (
                self._stage(guest) as stage,
                tempfile.TemporaryDirectory(dir=self.root) as tmp_dir,
            ):
                self._run_worker(guest, stage, "baseline")
                tmp = Path(tmp_dir)
                guest.download(f"{stage}/base.json", tmp / "base.json")
                baseline = read_json(tmp / "base.json")
                if self.base.exists() and read_json(self.base) != baseline:
                    raise ValueError("baseline changed")
                guest.download(f"{stage}/stats.json", tmp / "stats.json")
                atomic_json(self.root / "stats.json", read_json(tmp / "stats.json"))
                if not self.base.exists():
                    atomic_json(self.base, baseline)
                self._baseline_seen = True

    def capture(
        self,
        guest: Any,
        prefix: dict[str, Any],
        turns: list[dict[str, Any]],
        ack: int,
        *,
        non_resumable: bool = False,
    ) -> str:
        if non_resumable or ack != prefix["next_turn"]:
            raise ValueError("no resumable harness boundary")
        if sha256_bytes(encoded_json(turns)) != prefix["prefix_sha256"]:
            raise ValueError("trajectory prefix digest mismatch")
        with (
            self._stage(guest) as stage,
            tempfile.TemporaryDirectory(dir=self.root) as tmp_dir,
        ):
            tmp = Path(tmp_dir)
            guest.upload(self.base, f"{stage}/base.json")
            stats = self.root / "stats.json"
            if stats.exists():
                guest.upload(stats, f"{stage}/stats.json")
            self._run_worker(guest, stage, "capture")
            for part in ("tree.json", "workspace.diff", "delta.tar.gz"):
                remote = f"{stage}/{part}"
                checksum = guest.run(f"sha256sum {remote}").split()[0]
                guest.download(remote, tmp / part)
                if checksum != sha256_file(tmp / part):
                    raise ValueError(f"sandbox transfer checksum failed: {part}")
            atomic_json(tmp / "base.json", read_json(self.base))
            atomic_json(tmp / "prefix.json", turns)
            hashes: dict[str, str] = {}
            for part in PARTS:
                digest = sha256_file(tmp / part)
                with (tmp / part).open("rb") as stream:
                    os.fsync(stream.fileno())
                try:
                    os.link(tmp / part, self.blobs / digest)
                except FileExistsError:
                    if sha256_file(self.blobs / digest) != digest:
                        raise ValueError(f"corrupt shared blob: {digest}") from None
                hashes[part] = digest
            sync_dir(self.blobs)
            manifest = {
                "version": 2,
                "image": self.image,
                "roots": self.roots,
                "files": hashes,
                **prefix,
            }
            seal = sha256_bytes(encoded_json(manifest))
            atomic_json(self.root / seal / "checkpoint.json", manifest)
            return seal

    def verify(self, seal: str, prefix: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Path]]:
        if not isinstance(seal, str) or not SHA256_RE.fullmatch(seal):
            raise ValueError("invalid checkpoint seal")
        manifest = read_json(self.root / seal / "checkpoint.json")
        if (
            sha256_bytes(encoded_json(manifest)) != seal
            or manifest.get("version") not in (1, 2)
            or manifest.get("image") != self.image
            or manifest.get("roots") != self.roots
        ):
            raise ValueError("checkpoint manifest mismatch")
        if prefix != {k: manifest.get(k) for k in prefix} or set(manifest["files"]) != set(PARTS):
            raise ValueError("checkpoint prefix mismatch")
        paths: dict[str, Path] = {}
        for part, digest in manifest["files"].items():
            if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                raise ValueError(f"invalid checkpoint blob digest: {part}")
            legacy = self.root / "blobs" / digest
            blob_path = legacy if legacy.exists() else self.blobs / digest
            if sha256_file(blob_path) != digest:
                raise ValueError(f"checkpoint checksum failed: {part}")
            paths[part] = blob_path
        if sha256_bytes(encoded_json(read_json(paths["prefix.json"]))) != prefix["prefix_sha256"]:
            raise ValueError("corrupt trajectory prefix")
        return manifest, paths

    def hydrate(self, guest: Any, seal: str, prefix: dict[str, Any], incarnation: int) -> dict[str, Any]:
        manifest, paths = self.verify(seal, prefix)
        with self._stage(guest) as stage:
            for part in ("tree.json", "base.json", "delta.tar.gz"):
                remote = f"{stage}/{part}"
                guest.upload(paths[part], remote)
                if guest.run(f"sha256sum {remote}").split()[0] != manifest["files"][part]:
                    raise ValueError(f"rehydration upload checksum failed: {part}")
            self._run_worker(guest, stage, "restore")
        return {
            **prefix,
            "incarnation": incarnation,
            "workspace_sha256": manifest["files"]["tree.json"],
        }


def run_layer3_handover(
    *,
    job_root: Path,
    generation_id: str,
    trials: list[str],
    fleet: Any,
    invalidate_agents: Any,
    switch_gpus: Any,
    get_prefix: Any,
    get_turns: Any,
    get_incarnation: Any,
    workers: int = 48,
    drain_timeout: float = 90.0,
    resume_from_seals: bool = False,
) -> dict[str, Any]:
    """Coordinate Layer 3 capture -> destroy -> absence barrier -> GPU switch -> hydrate."""
    if workers < 1:
        raise ValueError("workers must be positive")
    receipt_path = job_root / "handovers" / f"{validate_identifier(generation_id)}.json"
    times: dict[str, list[float]] = {k: [] for k in ("capture", "destroy", "spawn", "hydrate", "total")}
    timing_lock = threading.Lock()
    start = time.monotonic()

    def timed(stage: str, fn: Any, *args: Any) -> Any:
        t0 = time.monotonic()
        try:
            return fn(*args)
        finally:
            with timing_lock:
                times[stage].append(time.monotonic() - t0)

    def capture_one(trial: str) -> tuple[str, dict[str, Any]]:
        try:
            ck = fleet.checkpointer(trial)
            ack = fleet.boundary(trial, drain_timeout)
            prefix = get_prefix(trial)
            turns = get_turns(trial)
            seal = ck.capture(
                fleet.guest(trial),
                prefix,
                turns,
                ack,
                non_resumable=fleet.non_resumable(trial),
            )
            ck.verify(seal, prefix)
            return trial, {"seal": seal, "next_turn": ack}
        except Exception as exc:  # noqa: BLE001 - isolate per-trial failure to restart_from_zero
            return trial, {"restart_from_zero": str(exc)}

    if resume_from_seals:
        receipt = read_json(receipt_path)
        records = receipt["trials"]
        old_ids = receipt.get("absent", [])
        resumable = {t for t, rec in records.items() if "seal" in rec}
        if (
            receipt.get("mode") != "long"
            or "absent" not in receipt
            or len(old_ids) != len(records)
            or len(set(old_ids)) != len(old_ids)
            or resumable != set(trials)
            or not fleet.absent(old_ids)
        ):
            raise RuntimeError("unverified durable sandbox deletion barrier")
    else:
        receipt = {"mode": "long", "trials": {}}
        with ThreadPoolExecutor(workers) as pool:
            receipt["trials"] = dict(pool.map(lambda t: timed("capture", capture_one, t), trials))
            invalidate_agents({t: "seal" not in rec for t, rec in receipt["trials"].items()})
            atomic_json(receipt_path, receipt)
            old_ids = [fleet.guest(t).id for t in trials]
            list(pool.map(lambda t: timed("destroy", fleet.destroy, t), trials))
            if not fleet.absent(old_ids):
                raise RuntimeError("owned old sandbox still present")
            receipt["absent"] = old_ids
            receipt["latency_seconds"] = {
                stage: latency_distribution(times[stage]) for stage in ("capture", "destroy")
            }
            atomic_json(receipt_path, receipt)

    binding = switch_gpus()
    receipt["binding"] = binding

    def restore_one(trial: str) -> str | None:
        record = receipt["trials"][trial]
        if "seal" not in record:
            return None
        spawned = False
        try:
            guest = timed("spawn", fleet.spawn, trial)
            spawned = True
            ticket = timed(
                "hydrate",
                fleet.checkpointer(trial).hydrate,
                guest,
                record["seal"],
                get_prefix(trial),
                get_incarnation(trial),
            )
            fleet.launch(trial, ticket)
            record.update(ticket)
            return None
        except Exception as exc:  # noqa: BLE001 - isolate failed trial so healthy trials resume
            record.pop("seal", None)
            record["restart_from_zero"] = str(exc)
            if spawned:
                try:
                    fleet.destroy(trial)
                except Exception as cleanup:  # noqa: BLE001 - record cleanup error without aborting pool
                    record["cleanup_error"] = str(cleanup)
            return trial

    with ThreadPoolExecutor(workers) as pool:
        failed = {t: True for t in pool.map(restore_one, trials) if t is not None}
        if failed:
            invalidate_agents(failed)
        atomic_json(receipt_path, receipt)

    receipt["seconds"] = time.monotonic() - start
    times["total"].append(receipt["seconds"])
    measurements = {stage: latency_distribution(values) for stage, values in times.items()}
    if resume_from_seals:
        previous = receipt.get("latency_seconds", {})
        for stage in ("capture", "destroy"):
            if stage in previous:
                measurements[stage] = previous[stage]
    receipt["latency_seconds"] = measurements
    atomic_json(receipt_path, receipt)
    return receipt
