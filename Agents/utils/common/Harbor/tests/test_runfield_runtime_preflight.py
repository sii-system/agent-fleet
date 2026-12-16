"""Test Runfield launch checks for native archive support and caller-supplied Toolkits."""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

HARBOR_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARBOR_DIR))

from harbor_environment_adapters.providers.runfield_controller.runtime_preflight import (
    validate_runfield_launch,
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


def _status():
    return {
        "api_version": "sandbox-lifecycle/v1alpha1",
        "status": "ok",
        "result": {
            "ready": True,
            "nodes": [
                {
                    "node_id": "pool-container",
                    "reachable": True,
                    "status": {
                        "ready": True,
                        "capabilities": {"backend": "container", "archive_transfer": True},
                    },
                },
                {
                    "node_id": "pool-fullvm",
                    "reachable": True,
                    "status": {"ready": True, "capabilities": {"backend": "fullvm"}},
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
        message = validate_runfield_launch(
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
            validate_runfield_launch(
                {
                    "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
                    "RUNFIELD_USER": "nightly",
                },
                opener=object(),
            )

    def test_native_archive_support_is_required_without_guest_fallback(self):
        payload = _status()
        payload["result"]["nodes"][0]["status"]["capabilities"].pop("archive_transfer")
        with self.assertRaisesRegex(ValueError, "native archive transfer.*pool-container"):
            validate_runfield_launch(
                {"RUNFIELD_CONTROLLER_ENDPOINT": "http://controller"},
                opener=_Opener(payload),
            )

    def test_accepts_tenant_pool_without_static_agent_runtimes(self):
        config = {
            "AGENT": "claude-code",
            "CLAUDE_CODE_VERSION": "2.1.90",
            "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
            "RUNFIELD_TOOLKITS": json.dumps(
                ["registry.example:443/toolkits/claude-code@sha256:" + "a" * 64]
            ),
        }
        message = validate_runfield_launch(config, opener=_Opener(_status()))
        self.assertIn("native archive transfer on 1 ready Nodes", message)

    def test_requires_a_published_digest_for_a_managed_agent(self):
        config = {
            "AGENT": "claude-code",
            "CLAUDE_CODE_VERSION": "2.1.90",
            "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
        }
        with self.assertRaisesRegex(ValueError, "RUNFIELD_TOOLKITS.*claude-code@2.1.90"):
            validate_runfield_launch(config, opener=object())

    def test_rejects_tags_tagged_digests_and_too_many_toolkits(self):
        ref = "registry.example/toolkits/claude-code"
        for value in (
            [ref + ":latest"],
            [ref + ":stable@sha256:" + "a" * 64],
            [ref + "@sha256:" + "a" * 64] * 9,
            {"toolkits": [ref]},
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Runfield toolkits"):
                validate_runfield_launch(
                    {"RUNFIELD_TOOLKITS": json.dumps(value)}, opener=object()
                )

    def test_ignores_ready_microvm_nodes_without_container_archive_transfer(self):
        payload = _status()
        payload["result"]["nodes"].append(
            {
                "node_id": "pool-microvm",
                "reachable": True,
                "status": {"ready": True, "capabilities": {"backend": "microvm"}},
            }
        )
        message = validate_runfield_launch(
            {"RUNFIELD_CONTROLLER_ENDPOINT": "http://controller"},
            opener=_Opener(payload),
        )
        self.assertIn("native archive transfer on 1 ready Nodes", message)

    def test_rejects_cluster_with_only_vm_nodes_ready(self):
        payload = _status()
        payload["result"]["nodes"] = [
            {
                "node_id": "pool-fullvm",
                "reachable": True,
                "status": {"ready": True, "capabilities": {"backend": "fullvm"}},
            },
            {
                "node_id": "pool-microvm",
                "reachable": True,
                "status": {"ready": True, "capabilities": {"backend": "microvm"}},
            },
        ]
        with self.assertRaisesRegex(ValueError, "no schedulable ready container Nodes"):
            validate_runfield_launch(
                {"RUNFIELD_CONTROLLER_ENDPOINT": "http://controller"},
                opener=_Opener(payload),
            )

    def test_rejects_mutable_versions_before_network_access(self):
        config = {
            "AGENT": "opencode",
            "OPENCODE_VERSION": "latest",
            "RUNFIELD_CONTROLLER_ENDPOINT": "http://controller",
        }
        with self.assertRaisesRegex(ValueError, "exact OPENCODE_VERSION"):
            validate_runfield_launch(config, opener=object())


if __name__ == "__main__":
    unittest.main()
