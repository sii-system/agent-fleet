"""Fit nightly session names into Zellij's Linux Unix-domain socket path."""

import hashlib
import os
import re
import sys


def session_name(name: str) -> str:
    # Zellij appends the contract version to the socket directory. Leave room
    # for the version and separators, and follow Harbor's 40-byte default cap.
    runtime = (
        os.getenv("XDG_RUNTIME_DIR")
        or os.getenv("AGENT_FLEET_RUNTIME_DIR")
        or f"/tmp/agent-fleet-z-{os.getuid()}"
    )
    directory = os.getenv("ZELLIJ_SOCKET_DIR") or os.path.join(runtime, "zellij")
    limit = min(40, 107 - len(os.fsencode(directory)) - len("/contract_version_1/"))
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip(".-") or "run"
    if safe == name and len(safe) <= limit:
        return safe
    if limit < 14:
        raise ValueError("Set ZELLIJ_SOCKET_DIR to a shorter private directory")
    suffix = hashlib.sha256(name.encode()).hexdigest()[:12]
    return f"{safe[:limit - 13]}-{suffix}"


if __name__ == "__main__":
    print(session_name(sys.argv[1]))
