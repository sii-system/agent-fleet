"""Validate Toolkit inputs and Runfield native archive support before launch."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener

from .toolkits import parse_toolkits

_API_VERSION = "sandbox-lifecycle/v1alpha1"
_MAX_STATUS_BYTES = 1 << 20
_AGENT_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?")
_AGENT_VERSION_ENV = {
    "pi": "PI_VERSION",
    "claude-code": "CLAUDE_CODE_VERSION",
    "opencode": "OPENCODE_VERSION",
}


def validate_runfield_launch(
    config: Mapping[str, str], *, opener: Any | None = None
) -> str:
    """Check Toolkit configuration and leave Toolkit placement to Sandbox creation."""
    toolkits = parse_toolkits(config.get("RUNFIELD_TOOLKITS", ""))
    agent = config.get("AGENT", "").strip()
    version_env = _AGENT_VERSION_ENV.get(agent)
    if version_env:
        version = config.get(version_env, "").strip()
        if not _AGENT_VERSION.fullmatch(version):
            raise ValueError(f"Runfield Agent Toolkit requires an exact {version_env} version")
        if not toolkits:
            raise ValueError(f"RUNFIELD_TOOLKITS must include the published {agent}@{version} Toolkit digest")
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
        node for node in result["nodes"] if _is_ready_container_node(node)
    ]
    if not ready_nodes:
        raise ValueError("Runfield Controller has no schedulable ready container Nodes")
    missing_archive = [
        str(node.get("node_id") or "<unknown>") for node in ready_nodes
        if (node["status"].get("capabilities") or {}).get("archive_transfer") is not True
    ]
    if missing_archive:
        raise ValueError(
            "Runfield native archive transfer is unavailable on ready Nodes: "
            + ", ".join(missing_archive)
        )
    return f"Runfield native archive transfer on {len(ready_nodes)} ready Nodes"


def _is_ready_container_node(node: dict[str, Any]) -> bool:
    status = node.get("status")
    if node.get("reachable") is not True or not isinstance(status, dict):
        return False
    if status.get("ready") is not True:
        return False
    capabilities = status.get("capabilities")
    backend = capabilities.get("backend") if isinstance(capabilities, dict) else None
    return backend in {None, "", "container"}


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
