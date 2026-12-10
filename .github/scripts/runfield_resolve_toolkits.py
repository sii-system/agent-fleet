"""Resolve RUNFIELD_TOOLKITS for nightly Runfield benchmark workflows."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_MAX_RESPONSE_BYTES = 1 << 20
_DIGEST_REFERENCE = re.compile(
    r"(?:\[[0-9a-fA-F:]+\]|[a-zA-Z0-9][a-zA-Z0-9.-]*)(?::[0-9]{1,5})?"
    r"(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)+@sha256:[0-9a-f]{64}"
)


class ToolkitResolveError(RuntimeError):
    """A credential-safe Runfield Toolkit resolution failure."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _origin(endpoint: str, *, allow_insecure_http: bool) -> tuple[str, str]:
    invalid = "Runfield Registry endpoint must be an HTTP(S) origin"
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise ToolkitResolveError(invalid) from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.netloc.endswith(":")
        or port == 0
        or endpoint.strip() != endpoint
        or any(ch in endpoint for ch in ("\r", "\n", "\x00", "?", "#"))
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
    ):
        raise ToolkitResolveError(invalid)
    if parsed.scheme == "http" and not allow_insecure_http:
        raise ToolkitResolveError("plain HTTP requires --allow-insecure-http")
    return f"{parsed.scheme}://{parsed.netloc}", parsed.netloc


def _validate_configured(raw: str) -> list[str]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ToolkitResolveError("RUNFIELD_TOOLKITS must be a JSON array") from error
    if not isinstance(parsed, list) or not (1 <= len(parsed) <= 8):
        raise ToolkitResolveError(
            "RUNFIELD_TOOLKITS must contain between 1 and 8 OCI digest references"
        )
    if any(not isinstance(ref, str) or not _DIGEST_REFERENCE.fullmatch(ref) for ref in parsed):
        raise ToolkitResolveError(
            "RUNFIELD_TOOLKITS must contain canonical registry/repository@sha256 references"
        )
    return parsed


def _get_json(opener: Any, url: str, token: str, *, label: str) -> Any:
    request = Request(url, method="GET")
    request.add_unredirected_header("Authorization", f"Basic {token}")
    try:
        with opener.open(request, timeout=15) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        raise ToolkitResolveError(
            f"Runfield Registry {label} returned HTTP {error.code}"
        ) from None
    except (URLError, OSError):
        raise ToolkitResolveError(f"Runfield Registry {label} request failed") from None
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ToolkitResolveError(f"Runfield Registry {label} response too large")
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ToolkitResolveError(
            f"Runfield Registry {label} returned invalid JSON"
        ) from error


def _list_toolkit_projects(opener: Any, origin: str, token: str) -> list[str]:
    payload = _get_json(
        opener,
        f"{origin}/api/projects?{urlencode({'kind': 'toolkit'})}",
        token,
        label="/api/projects",
    )
    if not isinstance(payload, list) or not all(isinstance(p, str) for p in payload):
        raise ToolkitResolveError("Runfield Registry /api/projects returned invalid data")
    if payload:
        return payload
    fallback = _get_json(opener, f"{origin}/api/projects", token, label="/api/projects")
    if not isinstance(fallback, list) or not all(isinstance(p, str) for p in fallback):
        raise ToolkitResolveError("Runfield Registry /api/projects returned invalid data")
    return fallback


def _fetch_project_toolkits(
    opener: Any,
    origin: str,
    token: str,
    project: str,
    query_text: str = "",
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    offset = 0
    seen_offsets: set[int] = set()
    for _ in range(100):
        seen_offsets.add(offset)
        params: dict[str, object] = {
            "project": project,
            "kind": "toolkit",
            "state": "ready",
            "offset": offset,
        }
        if query_text:
            params["q"] = query_text
        payload = _get_json(
            opener,
            f"{origin}/api/artifacts?{urlencode(params)}",
            token,
            label="/api/artifacts",
        )
        batch = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(batch, list):
            raise ToolkitResolveError(
                "Runfield Registry /api/artifacts response is missing items"
            )
        items.extend(item for item in batch if isinstance(item, dict))
        next_offset = payload.get("next_offset", 0)
        if not next_offset:
            return items
        if type(next_offset) is not int or next_offset <= offset or next_offset in seen_offsets:
            raise ToolkitResolveError(
                "Runfield Registry /api/artifacts returned an invalid next_offset"
            )
        offset = next_offset
    raise ToolkitResolveError("Runfield Registry /api/artifacts exceeded page limit")


def _tag_matches_version(tag: str, version: str) -> bool:
    return tag in {version, f"v{version}"} or tag.startswith(
        (f"{version}-", f"v{version}-")
    )


def _select_toolkit(
    items: list[dict[str, Any]],
    *,
    authority: str,
    agent: str,
    version: str,
) -> tuple[str, bool]:
    agent_lower = agent.strip().lower()
    agent_alt = agent_lower.replace("-", "_")
    candidates: list[tuple[tuple[int, int, int, str], str, bool]] = []
    for item in items:
        if item.get("state") != "ready":
            continue
        repo = str(item.get("repository") or "").strip()
        digest = str(item.get("digest") or "").strip()
        reference = str(item.get("reference") or "").strip()
        if not reference and repo and digest:
            reference = f"{authority}/{repo}@{digest}"
        if not _DIGEST_REFERENCE.fullmatch(reference):
            continue
        repo_lower = repo.lower()
        leaf = repo_lower.rsplit("/", 1)[-1]
        if leaf in {agent_lower, agent_alt}:
            repo_rank = 2
        elif agent_lower in repo_lower or agent_alt in repo_lower:
            repo_rank = 1
        else:
            continue
        tags = [str(tag) for tag in (item.get("tags") or []) if isinstance(tag, str)]
        version_match = bool(version) and any(_tag_matches_version(tag, version) for tag in tags)
        updated = item.get("updated") if type(item.get("updated")) is int else 0
        candidates.append(((1 if version_match else 0, repo_rank, updated, reference), reference, version_match))
    if not candidates:
        available = [
            f"{item.get('repository', '<unknown>')}({','.join(item.get('tags') or [])})"
            for item in items
            if item.get("state") == "ready"
        ]
        summary = ", ".join(available) if available else "none"
        raise ToolkitResolveError(
            f"no ready Runfield Toolkit matched agent={agent!r} version={version!r}; "
            f"available ready toolkits: {summary}"
        )
    candidates.sort(key=lambda entry: entry[0], reverse=True)
    _, reference, version_match = candidates[0]
    return reference, version_match


def resolve_toolkits(
    *,
    endpoint: str,
    username: str,
    password: str,
    agent: str,
    version: str = "",
    configured: str = "",
    allow_insecure_http: bool = False,
    opener: Any | None = None,
) -> list[str]:
    if configured.strip():
        return _validate_configured(configured)
    if not username or not password:
        raise ToolkitResolveError("RUNFIELD_USER and RUNFIELD_PASSWORD are required")
    origin, authority = _origin(endpoint, allow_insecure_http=allow_insecure_http)
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    transport = opener or build_opener(ProxyHandler({}), _NoRedirect())
    projects = _list_toolkit_projects(transport, origin, token)
    items: list[dict[str, Any]] = []
    for project in projects:
        items.extend(_fetch_project_toolkits(transport, origin, token, project, query_text=agent))
    if not items:
        for project in projects:
            items.extend(_fetch_project_toolkits(transport, origin, token, project, query_text=""))
    reference, version_match = _select_toolkit(
        items, authority=authority, agent=agent, version=version
    )
    if version and not version_match:
        print(
            f"warning: no Runfield Toolkit tag explicitly matched {agent}@{version}; "
            f"selected latest matching Toolkit {reference}",
            file=sys.stderr,
        )
    return [reference]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--version", default="")
    parser.add_argument("--configured", default="")
    parser.add_argument("--allow-insecure-http", action="store_true")
    args = parser.parse_args(argv)
    try:
        toolkits = resolve_toolkits(
            endpoint=args.endpoint,
            username=os.environ.get("RUNFIELD_USER", ""),
            password=os.environ.get("RUNFIELD_PASSWORD", ""),
            agent=args.agent,
            version=args.version,
            configured=args.configured,
            allow_insecure_http=args.allow_insecure_http,
        )
    except ToolkitResolveError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(toolkits, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
