"""Resolve RUNFIELD_TOOLKITS for nightly Runfield benchmark workflows."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener


def _get_json(opener: Any, url: str, token: str) -> Any:
    request = Request(url, method="GET")
    request.add_unredirected_header("Authorization", f"Basic {token}")
    try:
        with opener.open(request, timeout=15) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Runfield Registry {urlsplit(url).path} returned HTTP {error.code}") from None
    except URLError:
        raise RuntimeError(f"Runfield Registry {urlsplit(url).path} request failed") from None


def _fetch_project_toolkits(opener: Any, origin: str, token: str, project: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        query = urlencode({"project": project, "kind": "toolkit", "state": "ready", "offset": offset})
        payload = _get_json(opener, f"{origin}/api/artifacts?{query}", token)
        items.extend(payload.get("items") or [])
        next_offset = payload.get("next_offset") or 0
        if not next_offset:
            return items
        if next_offset <= offset:
            raise RuntimeError(f"Runfield Registry /api/artifacts did not advance next_offset: {next_offset}")
        offset = next_offset


def _tag_matches_version(tag: str, version: str) -> bool:
    return tag in {version, f"v{version}"} or tag.startswith((f"{version}-", f"v{version}-"))


def _select_toolkit(
    items: list[dict[str, Any]], *, authority: str, agent: str, version: str
) -> tuple[str, bool]:
    agent_lower = agent.strip().lower()
    agent_alt = agent_lower.replace("-", "_")
    candidates: list[tuple[tuple[int, int, int, str], str, bool]] = []
    for item in items:
        if item.get("state") != "ready":
            continue
        repo = str(item.get("repository") or "").strip()
        digest = str(item.get("digest") or "").strip()
        reference = str(item.get("reference") or "").strip() or (
            f"{authority}/{repo}@{digest}" if repo and digest else ""
        )
        if not reference:
            continue
        repo_lower = repo.lower()
        leaf = repo_lower.rsplit("/", 1)[-1]
        if leaf in {agent_lower, agent_alt}:
            repo_rank = 2
        elif agent_lower in repo_lower or agent_alt in repo_lower:
            repo_rank = 1
        else:
            continue
        tags = [tag for tag in (item.get("tags") or []) if isinstance(tag, str)]
        version_match = bool(version) and any(_tag_matches_version(tag, version) for tag in tags)
        updated = item.get("updated") if isinstance(item.get("updated"), int) else 0
        candidates.append(((int(version_match), repo_rank, updated, reference), reference, version_match))
    if not candidates:
        available = [
            f"{item.get('repository', '<unknown>')}({','.join(item.get('tags') or [])})"
            for item in items
            if item.get("state") == "ready"
        ]
        raise RuntimeError(
            f"no ready Runfield Toolkit matched agent={agent!r} version={version!r}; "
            f"available: {', '.join(available) or 'none'}"
        )
    _, reference, version_match = max(candidates, key=lambda entry: entry[0])
    return reference, version_match


def resolve_toolkits(
    *,
    endpoint: str,
    username: str,
    password: str,
    agent: str,
    version: str = "",
    configured: str = "",
    opener: Any | None = None,
) -> list[str]:
    if configured.strip():
        parsed = json.loads(configured)
        if not isinstance(parsed, list) or not parsed or not all(isinstance(ref, str) for ref in parsed):
            raise RuntimeError("RUNFIELD_TOOLKITS must be a non-empty JSON array of references")
        return parsed
    if not username or not password:
        raise RuntimeError("RUNFIELD_USER and RUNFIELD_PASSWORD are required")
    origin = endpoint.rstrip("/")
    authority = urlsplit(origin).netloc
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    transport = opener or build_opener(ProxyHandler({}))
    projects = _get_json(transport, f"{origin}/api/projects?kind=toolkit", token) or _get_json(
        transport, f"{origin}/api/projects", token
    )
    items: list[dict[str, Any]] = []
    for project in projects:
        items.extend(_fetch_project_toolkits(transport, origin, token, project))
    reference, version_match = _select_toolkit(items, authority=authority, agent=agent, version=version)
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
    args = parser.parse_args(argv)
    try:
        toolkits = resolve_toolkits(
            endpoint=args.endpoint,
            username=os.environ.get("RUNFIELD_USER", ""),
            password=os.environ.get("RUNFIELD_PASSWORD", ""),
            agent=args.agent,
            version=args.version,
            configured=args.configured,
        )
    except (RuntimeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(toolkits, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
