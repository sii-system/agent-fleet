#!/usr/bin/env python3
"""Opt-in Layer 2 rollout pause/quiesce helpers for GPU handover continuity.

All helpers are inactive unless ``RL_CONTINUITY_URL`` is configured on the host.
Credentials (``RL_CONTINUITY_ADMIN_TOKEN``) come strictly from host environment.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import urlparse

T = TypeVar("T")

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
PAUSE_MODES = frozenset({"hold", "retry"})
ADMISSION_OPEN_PHASES = frozenset({"ACTIVE"})


class RolloutQuiescingError(RuntimeError):
    """Raised when new trial admission is paused for a GPU handover."""

    def __init__(self, phase: str, retry_after: int = 2) -> None:
        self.phase = phase
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"rollout admission paused while continuity authority is {phase}")


def continuity_url() -> str:
    """Return the configured CPU continuity control URL, or empty if disabled."""
    raw = os.environ.get("RL_CONTINUITY_URL", "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("RL_CONTINUITY_URL must be an http or https URL with a host")
    if any(ord(ch) < 32 for ch in raw):
        raise ValueError("RL_CONTINUITY_URL cannot contain control characters")
    return raw.rstrip("/")


def continuity_admin_token() -> str:
    return os.environ.get("RL_CONTINUITY_ADMIN_TOKEN", "").strip()


def continuity_enabled() -> bool:
    return bool(continuity_url())


def fetch_continuity_state(
    base_url: str | None = None,
    admin_token: str | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Read ``GET /control/state`` from the CPU continuity authority."""
    url = (base_url if base_url is not None else continuity_url()).rstrip("/")
    if not url:
        raise ValueError("RL_CONTINUITY_URL is not configured")
    token = continuity_admin_token() if admin_token is None else admin_token
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{url}/control/state", headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        data = json.load(resp)
    if not isinstance(data, dict):
        raise ValueError("continuity /control/state must return a JSON object")
    return data


def check_admission_open(
    status_fn: Callable[[], dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Return ``(is_open, phase)``; always open when continuity is disabled."""
    if status_fn is None:
        if not continuity_enabled():
            return True, "DISABLED"
        state = fetch_continuity_state()
    else:
        state = status_fn()
    phase = str(state.get("phase") or "").strip().upper()
    return phase in ADMISSION_OPEN_PHASES, phase or "UNKNOWN"


def validate_continuity_options(options: dict[str, Any]) -> dict[str, Any]:
    """Validate optional per-request Layer 2 continuity metadata."""
    validated: dict[str, Any] = {}
    if "continuity_job_id" in options:
        job_id = str(options["continuity_job_id"]).strip()
        if not IDENTIFIER_RE.fullmatch(job_id):
            raise ValueError("continuity_job_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}")
        validated["continuity_job_id"] = job_id
    if "policy_checkpoint_digest" in options:
        digest = str(options["policy_checkpoint_digest"]).strip().lower()
        if not SHA256_RE.fullmatch(digest):
            raise ValueError("policy_checkpoint_digest must be a 64-character lowercase SHA-256 hex digest")
        validated["policy_checkpoint_digest"] = digest
    if "agent_incarnation" in options:
        raw = options["agent_incarnation"]
        if isinstance(raw, bool):
            raise ValueError("agent_incarnation must be a non-negative integer")
        incarnation = int(raw)
        if incarnation < 0:
            raise ValueError("agent_incarnation must be a non-negative integer")
        validated["agent_incarnation"] = incarnation
    if "pause_mode" in options:
        mode = str(options["pause_mode"]).strip().lower()
        if mode not in PAUSE_MODES:
            raise ValueError(f"pause_mode must be one of {sorted(PAUSE_MODES)}")
        validated["pause_mode"] = mode
    return validated


def build_continuity_headers(
    request: dict[str, Any],
    base_headers: dict[str, str],
) -> dict[str, str]:
    """Return a copy of ``base_headers`` augmented with validated continuity headers."""
    merged = dict(base_headers)
    opts = validate_continuity_options(
        {
            k: request[k]
            for k in (
                "continuity_job_id",
                "policy_checkpoint_digest",
                "agent_incarnation",
                "pause_mode",
            )
            if k in request and request[k] not in (None, "")
        }
    )
    if "continuity_job_id" in opts:
        merged["X-Job-Id"] = opts["continuity_job_id"]
    if "policy_checkpoint_digest" in opts:
        merged["X-Policy-Digest"] = opts["policy_checkpoint_digest"]
    if "agent_incarnation" in opts:
        merged["X-Agent-Incarnation"] = str(opts["agent_incarnation"])
    if "pause_mode" in opts:
        merged["X-Pause-Mode"] = opts["pause_mode"]
    return merged


class ActiveBudget:
    """Pause-adjusted timeout budget that subtracts proxy ``pause_duration``."""

    def __init__(
        self,
        status_fn: Callable[[], dict[str, Any]],
        seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if seconds < 0:
            raise ValueError("budget seconds must be non-negative")
        self._status_fn = status_fn
        self._seconds = float(seconds)
        self._clock = clock
        self._paused_at_start = float(status_fn().get("pause_duration", 0.0))
        self._start = clock()

    def remaining(self) -> float:
        elapsed = max(0.0, self._clock() - self._start)
        paused = max(0.0, float(self._status_fn().get("pause_duration", 0.0)) - self._paused_at_start)
        active_elapsed = max(0.0, elapsed - paused)
        return self._seconds - active_elapsed


async def wait_active(
    awaitable: Awaitable[T],
    seconds: float | None,
    status_fn: Callable[[], dict[str, Any]],
    *,
    poll: float = 1.0,
) -> T:
    """Await ``awaitable`` using a pause-adjusted active timeout budget."""
    task = asyncio.ensure_future(awaitable)
    try:
        if seconds is None:
            return await task
        budget = await asyncio.to_thread(ActiveBudget, status_fn, seconds)
        while not task.done():
            remain = await asyncio.to_thread(budget.remaining)
            if remain <= 0:
                raise TimeoutError("active rollout budget expired")
            await asyncio.wait([task], timeout=min(poll, remain))
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def extend_sandbox_ttl(
    update_fn: Callable[[int], Any],
    minutes: int,
    *,
    attempts: int = 3,
    backoff: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """Extend a sandbox's TTL during a Layer 2 pause with bounded throttle retries."""
    if minutes < 1:
        raise ValueError("TTL extension minutes must be positive")
    if attempts < 1:
        raise ValueError("attempts must be positive")
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            return update_fn(minutes)
        except Exception as exc:  # noqa: BLE001 - provider SDK throttle/transient errors vary by client
            last_error = exc
            if attempt + 1 >= attempts:
                break
            sleep(backoff * (2**attempt))
    assert last_error is not None
    raise last_error
