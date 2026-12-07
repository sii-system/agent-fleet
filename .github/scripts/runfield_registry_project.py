#!/usr/bin/env python3
"""Create or verify the Runfield Registry project used by nightly images."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_PROJECT = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_MAX_RESPONSE_BYTES = 1 << 20


class ProjectError(RuntimeError):
    """A credential-safe project bootstrap failure."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _origin(endpoint: str, *, allow_insecure_http: bool) -> str:
    invalid = "Runfield Registry endpoint must be an HTTP(S) origin"
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise ProjectError(invalid) from None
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
        raise ProjectError(invalid)
    if parsed.scheme == "http" and not allow_insecure_http:
        raise ProjectError("plain HTTP requires --allow-insecure-http")
    return f"{parsed.scheme}://{parsed.netloc}"


def _request(
    opener: Any,
    method: str,
    url: str,
    username: str,
    password: str,
):
    request = Request(url, method=method)
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    request.add_unredirected_header("Authorization", f"Basic {token}")
    return opener.open(request, timeout=30)


def ensure_project(
    endpoint: str,
    project: str,
    username: str,
    password: str,
    *,
    allow_insecure_http: bool = False,
    opener: Any | None = None,
) -> str:
    """Create a project idempotently and verify artifact-list access."""

    origin = _origin(endpoint, allow_insecure_http=allow_insecure_http)
    if len(project) > 128 or not _PROJECT.fullmatch(project):
        raise ProjectError("Runfield Registry project name is invalid")
    if not username or not password:
        raise ProjectError("RUNFIELD_USER and RUNFIELD_PASSWORD are required")
    transport = opener or build_opener(ProxyHandler({}), _NoRedirect())
    project_url = f"{origin}/api/projects/{quote(project, safe='')}"
    created = False
    try:
        with _request(transport, "POST", project_url, username, password) as response:
            if response.status != 201:
                raise ProjectError(
                    f"Runfield Registry project create returned HTTP {response.status}"
                )
            created = True
    except HTTPError as error:
        status = error.code
        error.close()
        if status != 409:
            raise ProjectError(
                f"Runfield Registry project create returned HTTP {status}"
            ) from None
    except (URLError, TimeoutError, OSError) as error:
        raise ProjectError("Runfield Registry project create could not connect") from error

    query = urlencode({"project": project, "offset": 0})
    try:
        with _request(
            transport,
            "GET",
            f"{origin}/api/artifacts?{query}",
            username,
            password,
        ) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        status = error.code
        error.close()
        raise ProjectError(
            f"Runfield Registry project access returned HTTP {status}"
        ) from None
    except (URLError, TimeoutError, OSError) as error:
        raise ProjectError("Runfield Registry project access could not connect") from error
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ProjectError("Runfield Registry project response is too large")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProjectError("Runfield Registry project response is invalid JSON") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ProjectError("Runfield Registry project response is invalid")
    return "created" if created else "existing"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--allow-insecure-http", action="store_true")
    args = parser.parse_args(argv)
    try:
        status = ensure_project(
            args.endpoint,
            args.project,
            os.environ.get("RUNFIELD_USER", ""),
            os.environ.get("RUNFIELD_PASSWORD", ""),
            allow_insecure_http=args.allow_insecure_http,
        )
    except ProjectError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    print(f"Runfield Registry project {args.project}: {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
