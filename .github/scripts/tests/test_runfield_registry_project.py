from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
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


def _delete_error(status, code, message):
    body = json.dumps({"code": code, "error": message}, ensure_ascii=False).encode()
    return HTTPError("project", status, "delete failed", {}, io.BytesIO(body))


def _page(*items, next_offset=0):
    return _Response(json.dumps({"items": items, "next_offset": next_offset}).encode())


class NightlyArtifactCleanupTest(unittest.TestCase):
    project = "agent-fleet-nightly"
    digest = "sha256:" + "a" * 64

    def setUp(self):
        self.image = {"repository": f"{self.project}/task", "digest": self.digest}
        self.second = {"repository": f"{self.project}/nested/task", "digest": self.digest, "state": "failed"}

    def delete(self, opener, **options):
        return MODULE.delete_project_artifacts(
            "https://registry.example", self.project, "fake-user", "fake-password",
            opener=opener, **options,
        )

    def test_guards_refuse_wrong_project_foreign_repo_and_bad_digest(self):
        opener = _Opener([])
        with (
            patch.dict(os.environ, {"RUNFIELD_USER": "fake-user", "RUNFIELD_PASSWORD": "fake-pass"}),
            patch.object(MODULE, "build_opener", return_value=opener),
            redirect_stderr(io.StringIO()),
        ):
            for project, flags in (
                ("terminal-bench21", []),
                ("agent-toolkits", ["--require-project", "agent-toolkits"]),
                (self.project, ["--require-project", ""]),
                (self.project + "/../other", []),
            ):
                self.assertEqual(MODULE.main([
                    "--delete-artifacts", "--endpoint", "https://registry.example",
                    "--project", project, *flags,
                ]), 1)
        self.assertEqual(opener.requests, [])

        for bad_item, pattern in (
            ({**self.image, "repository": "terminal-bench21/task"}, "repository"),
            ({**self.image, "repository": self.project + "-other/task"}, "repository"),
            ({"repository": self.second["repository"], "digest": "sha256:bad"}, "digest"),
            ({"repository": self.second["repository"]}, "digest"),
        ):
            page_opener = _Opener([_page(self.image, next_offset=1), _page(bad_item)])
            with self.subTest(bad_item=bad_item), self.assertRaisesRegex(MODULE.ProjectError, pattern):
                self.delete(page_opener)
            self.assertEqual([r.get_method() for r, _ in page_opener.requests], ["GET", "GET"])

    def test_deletes_paginated_unique_images_and_empty_noop(self):
        opener = _Opener([
            _page(self.image, {**self.image, "kind": "toolkit"}, next_offset=2),
            _page(self.second, self.image),
            _Response(status=204),
            HTTPError("artifact", 404, "absent", {}, io.BytesIO()),
            _page(),
        ])
        self.assertEqual(self.delete(opener), "deleted=1 absent=1")
        self.assertEqual([r.get_method() for r, _ in opener.requests], ["GET", "GET", "DELETE", "DELETE", "GET"])
        self.assertTrue(all(r.has_header("Authorization") for r, _ in opener.requests))

        empty = _Opener([_page()])
        with (
            redirect_stdout(io.StringIO()) as output,
            patch.dict(os.environ, {"RUNFIELD_USER": "fake-user", "RUNFIELD_PASSWORD": "fake-pass"}),
            patch.object(MODULE, "build_opener", return_value=empty),
        ):
            self.assertEqual(MODULE.main([
                "--delete-artifacts", "--endpoint", "http://registry.example",
                "--project", self.project, "--require-project", self.project, "--allow-insecure-http",
            ]), 0)
        self.assertIn("deleted=0 absent=0", output.getvalue())

    def test_retries_transient_errors_and_fails_fast_on_usage_unavailable(self):
        opener = _Opener([
            _page(self.image),
            _delete_error(409, "artifact_in_use", "in use"),
            _delete_error(503, "unavailable", "temporarily unavailable"),
            _Response(status=204),
            _page(),
        ])
        with patch.object(MODULE.time, "sleep"):
            self.assertEqual(self.delete(opener), "deleted=1 absent=0")

        unconfigured = _Opener([
            _page(self.image, self.second),
            _delete_error(503, "usage_unavailable", "usage check unavailable"),
        ])
        with patch.object(MODULE.time, "sleep") as sleep, self.assertRaisesRegex(
            MODULE.ProjectError, "503.*usage_unavailable.*usage_controllers"
        ):
            self.delete(unconfigured)
        sleep.assert_not_called()

    def test_partial_failure_redacts_secrets_and_reconciles_remaining(self):
        opener = _Opener([
            _page(self.image, self.second),
            _delete_error(500, "failed", "fake-password"),
            _Response(status=204),
            _page(next_offset=1),
            _page(self.image),
        ])
        with self.assertRaises(MODULE.ProjectError) as raised:
            self.delete(opener)
        message = str(raised.exception)
        self.assertIn("deleted=1", message)
        self.assertIn("HTTP 500", message)
        self.assertIn("1 image artifact", message)
        self.assertNotIn("fake-password", message)

    def test_shared_and_per_image_deadlines(self):
        class BusyImageOpener(_Opener):
            def open(self, request, timeout):
                if "repository=agent-fleet-nightly%2Ftask&" in request.full_url:
                    raise _delete_error(409, "artifact_in_use", "busy")
                return super().open(request, timeout)

        opener = BusyImageOpener([_page(self.image, self.second), _Response(status=204), _page(self.image)])
        with patch.object(MODULE, "time") as clock:
            delays = []
            clock.monotonic.side_effect = lambda: sum(delays)
            clock.sleep.side_effect = delays.append
            with self.assertRaisesRegex(MODULE.ProjectError, "deleted=1.*Timed out.*409"):
                self.delete(opener, timeout_sec=200)
        self.assertLessEqual(sum(delays), 120)
        self.assertIn("%2Fnested%2Ftask", opener.requests[-2][0].full_url)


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
