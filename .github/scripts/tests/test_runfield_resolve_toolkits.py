import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import runfield_resolve_toolkits as resolver


class RunfieldResolveToolkitsTest(unittest.TestCase):
    def test_returns_validated_configured_toolkits_without_http(self):
        ref = "10.254.73.22:8080/tools/claude-code@sha256:" + "a" * 64
        opener = Mock()
        result = resolver.resolve_toolkits(
            endpoint="http://10.254.73.22:8080",
            username="",
            password="",
            agent="claude-code",
            version="2.1.90",
            configured=json.dumps([ref]),
            allow_insecure_http=True,
            opener=opener,
        )
        self.assertEqual(result, [ref])
        opener.open.assert_not_called()

    def test_discovers_exact_version_toolkit_from_registry(self):
        older = "10.254.73.22:8080/tools/claude-code@sha256:" + "a" * 64
        matching = "10.254.73.22:8080/tools/claude-code@sha256:" + "b" * 64
        payload = {
            "items": [
                {
                    "repository": "tools/claude-code",
                    "digest": "sha256:" + "a" * 64,
                    "state": "ready",
                    "tags": ["2.1.80"],
                    "updated": 200,
                    "reference": older,
                },
                {
                    "repository": "tools/claude-code",
                    "digest": "sha256:" + "b" * 64,
                    "state": "ready",
                    "tags": ["2.1.90"],
                    "updated": 100,
                    "reference": matching,
                },
            ],
            "next_offset": 0,
        }
        opener = Mock()
        opener.open.side_effect = [
            io.BytesIO(json.dumps(["tools"]).encode()),
            io.BytesIO(json.dumps(payload).encode()),
        ]
        result = resolver.resolve_toolkits(
            endpoint="http://10.254.73.22:8080",
            username="fake-user",
            password="fake-password",
            agent="claude-code",
            version="2.1.90",
            allow_insecure_http=True,
            opener=opener,
        )
        self.assertEqual(result, [matching])
        self.assertIn("/api/projects?kind=toolkit", opener.open.call_args_list[0].args[0].full_url)
        self.assertIn("/api/artifacts?", opener.open.call_args_list[1].args[0].full_url)

    def test_reports_available_toolkits_when_no_match(self):
        payload = {
            "items": [
                {
                    "repository": "tools/opencode",
                    "digest": "sha256:" + "c" * 64,
                    "state": "ready",
                    "tags": ["1.19.5"],
                    "updated": 100,
                }
            ],
            "next_offset": 0,
        }
        opener = Mock()
        opener.open.side_effect = [
            io.BytesIO(json.dumps(["tools"]).encode()),
            io.BytesIO(json.dumps({"items": [], "next_offset": 0}).encode()),
            io.BytesIO(json.dumps(payload).encode()),
        ]
        with self.assertRaisesRegex(
            resolver.ToolkitResolveError, r"tools/opencode\(1\.19\.5\)"
        ):
            resolver.resolve_toolkits(
                endpoint="http://10.254.73.22:8080",
                username="fake-user",
                password="fake-password",
                agent="claude-code",
                version="2.1.90",
                allow_insecure_http=True,
                opener=opener,
            )


if __name__ == "__main__":
    unittest.main()
