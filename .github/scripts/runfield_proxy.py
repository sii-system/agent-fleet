"""Keep inherited SOCKS settings compatible with the Harbor HTTP client."""

import os
import re
import sys
from importlib.util import find_spec

HTTP_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


def sanitize_proxy_env():
    removed = [
        key
        for key in ("ALL_PROXY", "all_proxy")
        if re.match(r"socks[\w+.-]*://", os.getenv(key, "").strip(), re.IGNORECASE)
    ]
    if not removed:
        return []
    if any(os.getenv(key) for key in HTTP_PROXY_KEYS):
        reason = "HTTP(S) proxy configured"
    elif find_spec("socksio") is None:
        reason = "socksio unavailable"
    else:
        return []
    for key in removed:
        del os.environ[key]
    print(f"Runfield: ignoring SOCKS {', '.join(removed)} ({reason})", file=sys.stderr)
    return removed


if __name__ == "__main__":
    # Only emit variable names for the parent shell, never proxy URLs.
    for name in sanitize_proxy_env():
        print(name)
