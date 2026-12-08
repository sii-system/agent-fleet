"""Parse the ordered OCI digest references attached to a Sandbox create request."""

from __future__ import annotations

import json
import re

_DIGEST_REFERENCE = re.compile(
    r"(?:\[[0-9a-fA-F:]+\]|[a-zA-Z0-9][a-zA-Z0-9.-]*)(?::[0-9]{1,5})?"
    r"(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)+@sha256:[0-9a-f]{64}"
)


def parse_toolkits(value: str | list[str]) -> tuple[str, ...]:
    """Accept a JSON array or trial list containing at most eight canonical OCI digests."""
    if isinstance(value, str):
        if not value.strip():
            return ()
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError("RUNFIELD_TOOLKITS must be a JSON array") from error
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError("Runfield toolkits must be an array of at most eight OCI digest references")
    if any(not isinstance(ref, str) or not _DIGEST_REFERENCE.fullmatch(ref) for ref in value):
        raise ValueError("Runfield toolkits must contain canonical registry/repository@sha256 references")
    return tuple(value)
