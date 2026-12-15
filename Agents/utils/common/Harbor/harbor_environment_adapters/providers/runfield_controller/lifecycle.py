"""Map Harbor lifecycle calls to Runfield create, wait_ready, and close operations."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

_CREATE_FAILURE_STATES = {
    "create_failed", "recovery_required", "closed", "exited",
    "failed", "deleted", "stopped", "error", "terminated",
}
_CLOSE_TERMINAL_STATES = {"closed", "create_failed"}


def check_start_state(state: str | None, record: dict[str, Any]) -> None:
    if state in _CREATE_FAILURE_STATES:
        message = f"Runfield Sandbox entered terminal state {state}"
        if sandbox_id := record.get("sandbox_id"):
            message += f" (sandbox_id={sandbox_id})"
        # Only expose the public ErrorDetail fields, never the entire snapshot.
        detail = record.get("last_error")
        if isinstance(detail, dict):
            for key in ("code", "message"):
                value = detail.get(key)
                if isinstance(value, str) and value.strip():
                    message += ": " + " ".join(value.split())[:512]
        raise RuntimeError(message)


def sandbox_ready(record: dict[str, Any]) -> bool:
    state = record.get("state")
    check_start_state(state, record)
    observation = record.get("observation") or {}
    return state in {"ready", "running"} and observation.get("reachable") is True


class RunfieldLifecycleMixin:
    """Manage one Sandbox per trial through the public lifecycle state machine."""

    def _sandbox_request_id(self) -> str:
        context = str(getattr(self, "context_id", "") or "")
        material = f"{context}\0{self.session_id}\0{self._image_ref}"
        return "harbor-sandbox-" + hashlib.sha256(material.encode()).hexdigest()[:40]

    def _create_spec(self) -> dict[str, Any]:
        """Build the create spec with Toolkit digests in the caller-provided order."""
        spec: dict[str, Any] = {
            "request_id": self._sandbox_request_id(),
            "image": self._image_ref,
            "process": {
                "argv": [
                    "/bin/sh",
                    "-lc",
                    "trap : TERM INT; sleep infinity & wait",
                ],
                # Harbor 0.18 owns task-level environment in _persistent_env;
                # per-exec overlays are intentionally not active at creation.
                "env": dict(self._persistent_env),
                "user": "root",
            },
            "lifecycle": {"ttl_seconds": self._ttl_seconds},
            "image_delivery": {
                "mode": "lazy-required",
                "fallback": "none",
            },
        }
        if self._toolkits:
            spec["toolkits"] = list(self._toolkits)
        if self._network_mode != "none":
            spec["network_mode"] = self._network_mode
        return spec

    async def start(self, force_build: bool) -> None:
        if force_build:
            self.logger.warning(
                "Runfield uses the immutable image prepared by Agent Fleet; "
                "Harbor force_build is not forwarded to Controller"
            )
        self._validate_definition()
        spec = self._create_spec()
        try:
            record = await self._client.create_sandbox(spec)
            sandbox_id = record.get("sandbox_id")
            if not isinstance(sandbox_id, str) or not sandbox_id:
                raise RuntimeError("Runfield Controller returned no sandbox identity")
            self._sandbox_id = sandbox_id
            if not sandbox_ready(record):
                record = await self._client.wait_sandbox_ready(
                    sandbox_id, timeout_sec=self._ready_timeout_sec
                )
                if not sandbox_ready(record):
                    raise RuntimeError("Runfield Sandbox did not become reachable")
            self._harbor_dirs_prepared = False
            await self._upload_environment_dir_after_start()
            await self._materialize_read_only_mounts()
        except BaseException as exc:
            if not self._sandbox_id:
                err_sandbox_id = getattr(exc, "sandbox_id", None)
                err_sandbox_state = getattr(exc, "sandbox_state", None)
                if (
                    isinstance(err_sandbox_id, str)
                    and err_sandbox_id
                    and err_sandbox_state not in _CLOSE_TERMINAL_STATES
                ):
                    self._sandbox_id = err_sandbox_id
            if self._sandbox_id:
                await asyncio.shield(self.stop(delete=True))
            raise

    async def stop(self, delete: bool) -> None:
        sandbox_id = self._sandbox_id
        if not sandbox_id:
            return
        if not delete:
            self.logger.warning(
                "Runfield backend does not retain stopped Sandboxes; closing %s",
                sandbox_id,
            )
        record = await self._client.close_sandbox(
            sandbox_id,
            wait=True,
            timeout_sec=self._close_timeout_sec,
        )
        if isinstance(record, dict) and record.get("state") not in _CLOSE_TERMINAL_STATES:
            raise RuntimeError(
                f"Runfield Sandbox did not reach closed state: {record.get('state')}"
            )
        if self._sandbox_id == sandbox_id:
            self._sandbox_id = ""
