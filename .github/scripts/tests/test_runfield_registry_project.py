from __future__ import annotations

import base64
import importlib.util
import io
import json
import unittest
from pathlib import Path
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".github/scripts/runfield_registry_project.py"
SPEC = importlib.util.spec_from_file_location("runfield_registry_project", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class _Response(io.BytesIO):
    def __init__(self, payload=b"", status=200):
        super().__init__(payload)
        self.status = status


class _Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


class RunfieldRegistryProjectTest(unittest.TestCase):
    def test_creates_project_and_checks_access_with_basic_auth(self):
        opener = _Opener(
            [_Response(status=201), _Response(json.dumps({"items": []}).encode())]
        )

        status = MODULE.ensure_project(
            "http://registry.example:8080",
            "terminal-bench21",
            "nightly",
            "secret",
            allow_insecure_http=True,
            opener=opener,
        )

        self.assertEqual(status, "created")
        create, check = [request for request, _timeout in opener.requests]
        self.assertEqual(create.get_method(), "POST")
        self.assertEqual(
            create.full_url,
            "http://registry.example:8080/api/projects/terminal-bench21",
        )
        self.assertIn("project=terminal-bench21", check.full_url)
        expected = "Basic " + base64.b64encode(b"nightly:secret").decode()
        self.assertEqual(create.get_header("Authorization"), expected)
        self.assertEqual(check.get_header("Authorization"), expected)
        self.assertNotIn("secret", create.full_url)

    def test_conflict_is_idempotent_but_access_is_still_required(self):
        conflict = HTTPError("project", 409, "conflict", {}, io.BytesIO())
        opener = _Opener(
            [conflict, _Response(json.dumps({"items": []}).encode())]
        )
        self.assertEqual(
            MODULE.ensure_project(
                "https://registry.example",
                "terminal-bench21",
                "nightly",
                "secret",
                opener=opener,
            ),
            "existing",
        )

    def test_rejects_plain_http_without_explicit_opt_in(self):
        with self.assertRaisesRegex(MODULE.ProjectError, "allow-insecure-http"):
            MODULE.ensure_project(
                "http://registry.example",
                "terminal-bench21",
                "nightly",
                "secret",
            )


if __name__ == "__main__":
    unittest.main()
