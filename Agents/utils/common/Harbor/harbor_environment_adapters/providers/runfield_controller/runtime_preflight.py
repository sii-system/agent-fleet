"""Validate Runfield Agent Toolkit capabilities before Harbor batch startup."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener

_API_VERSION = "sandbox-lifecycle/v1alpha1"
_MAX_STATUS_BYTES = 1 << 20
_AGENT_VERSION_ENV = {
    "pi": "PI_VERSION",
    "claude-code": "CLAUDE_CODE_VERSION",
    "opencode": "OPENCODE_VERSION",
}


def required_agent_runtime(config: Mapping[str, str]) -> tuple[str, str] | None:
    """Return the exact runtime required by this Harbor invocation."""

    agent = config.get("AGENT", "").strip()
    version_env = _AGENT_VERSION_ENV.get(agent)
    if version_env is None:
        return None
    version = config.get(version_env, "").strip()
    if not version or version == "latest":
        raise ValueError(
            f"Runfield Agent Toolkit requires an exact {version_env} version"
        )
    return agent, version


def validate_runfield_agent_runtime(
    config: Mapping[str, str], *, opener: Any | None = None
) -> str | None:
    """Require every schedulable Runfield Node to expose one exact runtime."""

    required = required_agent_runtime(config)
    endpoint = config.get("RUNFIELD_CONTROLLER_ENDPOINT", "").rstrip("/")
    request = Request(endpoint + "/v1alpha1/status", method="GET")
    username = config.get("RUNFIELD_USER", "")
    password = config.get("RUNFIELD_PASSWORD", "")
    if bool(username) != bool(password):
        raise ValueError("RUNFIELD_USER and RUNFIELD_PASSWORD must be set together")
    if username:
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        # The default redirect handler drops unredirected headers when the
        # destination changes, so Controller credentials stay on this origin.
        request.add_unredirected_header("Authorization", f"Basic {token}")
    transport = opener or build_opener(ProxyHandler({}))
    try:
        with transport.open(request, timeout=15) as response:
            payload = response.read(_MAX_STATUS_BYTES + 1)
    except OSError as error:
        raise ValueError("Runfield Controller status preflight failed") from error
    if len(payload) > _MAX_STATUS_BYTES:
        raise ValueError("Runfield Controller status response exceeds protocol limit")
    try:
        envelope = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Runfield Controller status response is invalid JSON") from error
    result = _validated_status_result(envelope)
    ready_nodes = [
        node
        for node in result["nodes"]
        if node.get("reachable") is True
        and isinstance(node.get("status"), dict)
        and node["status"].get("ready") is True
    ]
    if not ready_nodes:
        raise ValueError("Runfield Controller has no schedulable ready Nodes")
    missing_archive = [
        str(node.get("node_id") or "<unknown>") for node in ready_nodes
        if (node["status"].get("capabilities") or {}).get("archive_transfer") is not True
    ]
    if missing_archive:
        raise ValueError(
            "Runfield native archive transfer is unavailable on ready Nodes: "
            + ", ".join(missing_archive)
        )
    if required is None:
        return f"Runfield native archive transfer on {len(ready_nodes)} ready Nodes"
    agent, version = required
    missing = [
        str(node.get("node_id") or "<unknown>")
        for node in ready_nodes
        if not _node_has_runtime(node["status"], agent, version)
    ]
    if missing:
        raise ValueError(
            f"Runfield Agent Toolkit is missing {agent}@{version} on ready Nodes: "
            + ", ".join(missing)
        )
    return f"Runfield Agent Toolkit: {agent}@{version} on {len(ready_nodes)} ready Nodes"


def _validated_status_result(envelope: Any) -> dict[str, Any]:
    if not isinstance(envelope, dict) or envelope.get("api_version") != _API_VERSION:
        raise ValueError("Runfield Controller returned an unsupported API version")
    result = envelope.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("nodes"), list):
        raise ValueError(  # noqa: TRY004 - protocol rejection is a launch error
            "Runfield Controller status response is missing Nodes"
        )
    if not all(isinstance(node, dict) for node in result["nodes"]):
        raise ValueError("Runfield Controller status response contains an invalid Node")
    return result


def _node_has_runtime(status: Mapping[str, Any], agent: str, version: str) -> bool:
    capabilities = status.get("capabilities")
    if not isinstance(capabilities, dict):
        return False
    runtimes = capabilities.get("agent_runtimes")
    if not isinstance(runtimes, list):
        return False
    return any(
        isinstance(runtime, dict)
        and runtime.get("agent") == agent
        and runtime.get("version") == version
        for runtime in runtimes
    )
