#!/usr/bin/env python3
"""Manage Runfield Registry projects and clean up nightly image artifacts."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_PROJECT = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
NIGHTLY_PROJECT = "agent-fleet-nightly"
_MAX_RESPONSE_BYTES = 1 << 20


class ProjectError(RuntimeError):
    """A credential-safe project access failure."""


class _UsageUnavailable(ProjectError):
    """The registry cannot verify artifact usage."""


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


def _basic_token(username: str, password: str) -> str:
    return base64.b64encode(f"{username}:{password}".encode()).decode("ascii")


def _request(
    opener: Any,
    method: str,
    url: str,
    username: str,
    password: str,
    *,
    timeout: float = 30,
):
    request = Request(url, method=method)
    request.add_unredirected_header("Authorization", f"Basic {_basic_token(username, password)}")
    return opener.open(request, timeout=timeout)


def validate_project(project: str) -> str:
    if len(project) > 128 or not _PROJECT.fullmatch(project):
        raise ProjectError("Runfield Registry project name is invalid")
    return project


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
    validate_project(project)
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

    _artifact_page(transport, origin, username, password, project=project, offset=0)
    return "created" if created else "existing"


def _delete_error_fields(error: HTTPError) -> tuple[str, str]:
    try:
        with error:
            payload = json.loads(error.read(4096))
    except (OSError, HTTPException, ValueError, RecursionError):
        # A proxy may return an empty, truncated or non-JSON response.
        return "", ""
    if not isinstance(payload, dict):
        return "", ""
    code, message = payload.get("code"), payload.get("error")
    return (
        code if isinstance(code, str) else "",
        message if isinstance(message, str) else "",
    )


def _delete_diagnostic(status: int, code: str, message: str, username: str, password: str) -> str:
    detail = f"HTTP {status}"
    secrets = (_basic_token(username, password), password, username)
    for key, value in (("code", code), ("error", message)):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        value = "".join(ch if ch.isprintable() else " " for ch in value)
        value = " ".join(value.split())[:256]
        if value:
            detail += f" {key}={value}"
    return detail


def _delete_with_retry(
    transport: Any,
    url: str,
    username: str,
    password: str,
    *,
    target: str,
    deadline: float,
) -> str:
    operation = "Runfield Registry artifact delete"
    delay = 1
    last_error = ""
    while (remaining := deadline - time.monotonic()) > 0:
        code = message = ""
        try:
            with _request(
                transport, "DELETE", url, username, password, timeout=min(30, remaining)
            ) as response:
                status = response.status
        except HTTPError as error:
            status = error.code
            code, message = _delete_error_fields(error)
        except (URLError, TimeoutError, OSError, HTTPException):
            raise ProjectError(f"{operation} could not connect") from None
        if status in (204, 404):
            return "deleted" if status == 204 else "absent"
        last_error = _delete_diagnostic(status, code, message, username, password)
        if status == 503 and code == "usage_unavailable":
            raise _UsageUnavailable(
                f"{operation} returned {last_error}. "
                "Check usage_controllers on runfield-registry before retrying."
            )
        if status not in (409, 503):
            raise ProjectError(f"{operation} returned {last_error}")
        if time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)
        delay = min(10, delay * 2)
    detail = f" ({last_error})" if last_error else ""
    raise ProjectError(f"Timed out deleting Runfield Registry artifact {target}{detail}")


def _artifact_page(transport, origin, username, password, *, deadline=None, **params):
    timeout = 30 if deadline is None else min(30, deadline - time.monotonic())
    if timeout <= 0:
        raise ProjectError("Timed out listing Runfield Registry artifacts")
    try:
        with _request(
            transport,
            "GET",
            f"{origin}/api/artifacts?{urlencode(params)}",
            username,
            password,
            timeout=timeout,
        ) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        status = error.code
        error.close()
        raise ProjectError(
            f"Runfield Registry project access returned HTTP {status}"
        ) from None
    except (URLError, TimeoutError, OSError, HTTPException) as error:
        raise ProjectError("Runfield Registry project access could not connect") from error
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ProjectError("Runfield Registry project response is too large")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProjectError("Runfield Registry project response is invalid JSON") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ProjectError("Runfield Registry project response is invalid")
    return payload


def _image_artifacts(transport, origin, username, password, *, project, deadline) -> Iterator[dict]:
    offset = 0
    while True:
        page = _artifact_page(
            transport, origin, username, password,
            project=project, kind="image", offset=offset, deadline=deadline,
        )
        for item in page["items"]:
            if not isinstance(item, dict):
                raise ProjectError("Runfield Registry returned an invalid artifact")
            if item.get("kind", "image") == "image":
                yield item
        next_offset = page.get("next_offset", 0)
        if type(next_offset) is not int or (next_offset != 0 and next_offset <= offset):
            raise ProjectError("Runfield Registry returned an invalid next_offset")
        if next_offset == 0:
            return
        offset = next_offset


def delete_project_artifacts(
    endpoint: str,
    project: str,
    username: str,
    password: str,
    *,
    allow_insecure_http: bool = False,
    require_project: str = NIGHTLY_PROJECT,
    opener: Any | None = None,
    timeout_sec: float = 600,
) -> str:
    """Delete nightly images by digest, leaving the registry project in place."""
    validate_project(project)
    if not require_project or project != require_project or project != NIGHTLY_PROJECT:
        raise ProjectError(
            f"Refusing to delete artifacts unless --project and --require-project equal {NIGHTLY_PROJECT}"
        )
    origin = _origin(endpoint, allow_insecure_http=allow_insecure_http)
    if not username or not password:
        raise ProjectError("RUNFIELD_USER and RUNFIELD_PASSWORD are required")
    transport = opener or build_opener(ProxyHandler({}), _NoRedirect())

    deadline = time.monotonic() + timeout_sec

    def images():
        return _image_artifacts(
            transport, origin, username, password, project=project, deadline=deadline
        )

    # Validate every page before deleting anything. Deleting during pagination shifts offsets.
    targets: dict[tuple[str, str], None] = {}
    for item in images():
        repository = item.get("repository")
        if (
            not isinstance(repository, str)
            or not repository.startswith(f"{project}/")
            or not all(_PROJECT.fullmatch(part) for part in repository.split("/")[1:])
        ):
            raise ProjectError(f"Refusing to delete artifacts with an invalid repository for {project}")
        digest = item.get("digest")
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ProjectError(f"Missing or invalid image digest for {repository}")
        targets[repository, digest] = None

    counts = {"deleted": 0, "absent": 0}
    failures = []
    for repository, digest in targets:
        now = time.monotonic()
        if now >= deadline:
            failures.append("Timed out deleting Runfield Registry artifacts")
            break
        query = urlencode({"repository": repository, "digest": digest})
        target = f"{repository}@{digest}"
        try:
            # Keep a single busy image from consuming the entire ten-minute sweep.
            status = _delete_with_retry(
                transport, f"{origin}/api/artifacts?{query}", username, password,
                target=target, deadline=min(deadline, now + 120),
            )
            counts[status] += 1
        except _UsageUnavailable:
            raise
        except ProjectError as error:
            failures.append(f"{target}: {error}")

    if targets:
        try:
            remaining = sum(1 for _ in images())
            if remaining:
                failures.append(f"{project} has {remaining} image artifact(s) remaining")
        except ProjectError as error:
            failures.append(f"Could not verify cleanup of {project}: {error}")
    summary = f"deleted={counts['deleted']} absent={counts['absent']}"
    if failures:
        raise ProjectError(f"{summary}. " + ". ".join(failures))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--delete-artifacts", action="store_true", help="delete nightly images only")
    parser.add_argument(
        "--require-project", default=NIGHTLY_PROJECT, help=f"artifact cleanup requires {NIGHTLY_PROJECT}"
    )
    parser.add_argument("--allow-insecure-http", action="store_true")
    args = parser.parse_args(argv)
    target = (
        args.endpoint,
        args.project,
        os.environ.get("RUNFIELD_USER", ""),
        os.environ.get("RUNFIELD_PASSWORD", ""),
    )
    try:
        if args.delete_artifacts:
            status = delete_project_artifacts(
                *target, allow_insecure_http=args.allow_insecure_http, require_project=args.require_project
            )
        else:
            status = ensure_project(*target, allow_insecure_http=args.allow_insecure_http)
    except ProjectError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    print(f"Runfield Registry project {args.project}: {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
