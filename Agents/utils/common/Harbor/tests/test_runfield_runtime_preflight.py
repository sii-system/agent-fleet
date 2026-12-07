"""Tests for Runfield Agent Toolkit startup preflight."""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

HARBOR_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARBOR_DIR))

from harbor_environment_adapters.providers.runfield_controller.runtime_preflight import (
    validate_runfield_agent_runtime,
)


class _Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _limit):
        return self.payload


class _Opener:
    def __init__(self, payload):
        self.payload = payload

    def open(self, request, timeout):
        assert request.full_url == "http://controller/v1alpha1/status"
        assert timeout == 15
        self.request = request
        return _Response(self.payload)


def _status(*runtimes):
    return {
        "api_version": "sandbox-lifecycle/v1alpha1",
        "status": "ok",
        "result": {
            "ready": True,
            "nodes": [
                {
                    "node_id": "node-a",
                    "reachable": True,
                    "status": {
                        "ready": True,
                        "capabilities": {"archive_transfer": True, "agent_runtimes": list(runtimes)},
                    },
                },
                {
                    "node_id": "node-offline",
                    "reachable": False,
                    "status": {"ready": False, "capabilities": {}},
                },
            ],
        },
    }


class RunfieldRuntimePreflightTests(unittest.TestCase):
    def test_sends_basic_auth_without_embedding_credentials_in_url(self):
        opener = _Opener(_status())
        message = validate_runfield_agent_runtime(
            {
                "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
                "RUNFIELD_USER": "nightly",
                "RUNFIELD_PASSWORD": "secret",
            },
            opener=opener,
        )
        expected = base64.b64encode(b"nightly:secret").decode("ascii")
        self.assertEqual(
            opener.request.get_header("Authorization"), f"Basic {expected}"
        )
        self.assertNotIn("nightly", opener.request.full_url)
        self.assertIn("native archive transfer", message)

    def test_rejects_partial_controller_credentials(self):
        with self.assertRaisesRegex(ValueError, "must be set together"):
            validate_runfield_agent_runtime(
                {
                    "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
                    "RUNFIELD_USER": "nightly",
                },
                opener=object(),
            )

    def test_native_archive_support_is_required_without_guest_fallback(self):
        payload = _status({"agent": "pi", "version": "1.3.0"})
        payload["result"]["nodes"][0]["status"]["capabilities"].pop("archive_transfer")
        with self.assertRaisesRegex(ValueError, "native archive transfer.*node-a"):
            validate_runfield_agent_runtime(
                {"AGENT": "pi", "PI_VERSION": "1.3.0", "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller"},
                opener=_Opener(payload),
            )

    def test_requires_runtime_on_every_schedulable_node(self):
        config = {
            "AGENT": "opencode",
            "OPENCODE_VERSION": "1.19.5",
            "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
        }
        message = validate_runfield_agent_runtime(
            config,
            opener=_Opener(_status({"agent": "opencode", "version": "1.19.5"})),
        )
        self.assertIn("opencode@1.19.5", message)

        with self.assertRaisesRegex(ValueError, "node-a"):
            validate_runfield_agent_runtime(config, opener=_Opener(_status()))

    def test_rejects_mutable_versions_before_network_access(self):
        config = {
            "AGENT": "opencode",
            "OPENCODE_VERSION": "latest",
            "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
        }
        with self.assertRaisesRegex(ValueError, "exact OPENCODE_VERSION"):
            validate_runfield_agent_runtime(config, opener=object())


if __name__ == "__main__":
    unittest.main()
