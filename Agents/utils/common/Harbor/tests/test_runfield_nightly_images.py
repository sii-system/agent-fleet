"""Runfield task image publication and offline worker handoff."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from task_image_manager import dataset_cli, launch, registry, task_cli

DIGEST = "sha256:" + "b" * 64


class RunfieldImagesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = self.root / "dataset" / "Owner__repo-1"
        self.task.mkdir(parents=True)
        self.ref = "ghcr.io/owner/sample:latest"
        (self.task / "task.toml").write_text(f'[environment]\ndocker_image = "{self.ref}"\n')
        self.config = {
            "HARBOR_TASK_IMAGE_REGISTRY_TYPE": "runfield",
            "HARBOR_ENVIRONMENT_TYPE": "runfield",
            "HARBOR_INCLUDE_TASKS": self.task.name,
            "DATASET_PATH": str(self.task.parent),
            "YICLOUD_HARBOR_HOST": "registry.example:8080",
            "YICLOUD_HARBOR_PROJECT": "sample",
            "YICLOUD_HARBOR_USERNAME": "fake-user",
            "YICLOUD_HARBOR_PASSWORD": "fake-pass",
        }
        env = patch.dict(os.environ, self.config, clear=True)
        env.start()
        self.addCleanup(env.stop)
        no_tools = patch("task_image_manager.service_images.shutil.which", return_value=None)
        no_tools.start()
        self.addCleanup(no_tools.stop)

    def test_external_mirror_and_offline_prebuilt_use_the_same_content_tag(self):
        self.assertEqual(dataset_cli.discover_tasks(self.task.parent), ([self.task], []))
        source_digest = "sha256:" + "a" * 64
        copied = []

        def skopeo(command, **kwargs):
            if command[1] == "login":
                return ""
            if command[1] == "copy":
                copied.append(command[-1])
                self.assertEqual(command[-2], "docker://ghcr.io/owner/sample@" + source_digest)
                self.assertNotIn("--src-tls-verify=false", command)
                Path(command[command.index("--digestfile") + 1]).write_text(DIGEST)
                return ""
            if "--no-creds" in command and "--format" not in command:
                return json.dumps({"Layers": [DIGEST]})
            if "--config" in command:
                return "{}"
            return source_digest if command[-1].endswith(self.ref) else DIGEST

        def bindings(*_args, **_kwargs):
            if not copied:
                return []
            return [{"digest": DIGEST, "tags": [copied[0].rsplit(":", 1)[1]], "updated": 1, "state": "ready"}]

        with (
            patch.object(registry.RegistryClient, "runfield_bindings", side_effect=bindings),
            patch.object(registry.SkopeoPublisher, "_run", side_effect=skopeo),
        ):
            prepared = task_cli.prepare_task_images(task_cli.parse_args([
                "--task-dir", str(self.task), "--cache-root", str(self.root / "cache"),
            ]))
        self.assertEqual(len(copied), 1)
        self.assertRegex(copied[0], r"/sample/owner-repo-1-[0-9a-f]{20}:main-[0-9a-f]{20}$")
        self.assertEqual(prepared.main_image_ref, copied[0][9:].rsplit(":", 1)[0] + "@" + DIGEST)
        self.assertEqual(prepared.manifest["services"]["main"]["image"]["source"], "external-mirror")
        os.environ["HARBOR_TASK_IMAGE_REQUIRE_PREBUILT"] = "1"
        self.assertEqual(launch.task_image_ref(os.environ), "")
        args = dataset_cli.parse_args([str(self.task.parent), "sample", "--prebuild-root", str(self.root / "runs")])
        with (
            patch.object(registry.RegistryClient, "runfield_bindings", side_effect=bindings),
            patch.object(registry.subprocess, "run", side_effect=AssertionError("no local tools")),
        ):
            self.assertEqual(dataset_cli.run(args), 0)
            manifest = next((self.root / "runs").glob("*/bundles/*.json"))
            self.assertEqual(launch.bundle_main_image(manifest), prepared.main_image_ref)
            (self.task / "task.toml").write_text('[environment]\ndocker_image = "other:latest"\n')
            with self.assertRaisesRegex(RuntimeError, "hash validation failed"):
                task_cli.prepare_task_images(task_cli.parse_args(["--task-dir", str(self.task)]))

    def test_upstream_digest_and_missing_image_cannot_bypass_registry(self):
        ref = "ghcr.io/example/sample@" + DIGEST
        (self.task / "task.toml").write_text(f'[environment]\ndocker_image = "{ref}"\n')
        os.environ["HARBOR_TASK_IMAGE_REQUIRE_PREBUILT"] = "1"
        self.assertEqual(launch.task_image_ref(os.environ), "")
        with (
            patch.object(registry.RegistryClient, "list_artifacts", return_value=[]),
            patch.object(registry.subprocess, "run", side_effect=AssertionError("no local tools")),
            self.assertRaisesRegex(RuntimeError, "required prebuilt"),
        ):
            task_cli.prepare_task_images(task_cli.parse_args(["--task-dir", str(self.task)]))
        os.environ["HARBOR_TASK_IMAGE_REGISTRY_TYPE"] = "harbor"
        self.assertEqual(launch.task_image_ref(os.environ), ref)

    def test_separate_verifier_resolves_independent_digest_in_same_repository(self):
        from harbor_environment_adapters.providers.runfield_controller.adapter import (
            RunfieldSandboxEnvironment,
        )

        (self.task / "task.toml").write_text('[verifier]\nenvironment_mode="separate"\n')
        for folder in ("tests", "environment"):
            (self.task / folder).mkdir()
            (self.task / folder / "Dockerfile").write_text(f"FROM {folder}\n")
        path = self.root / "bundle.json"
        options = ["--task-dir", str(self.task), "--bundle-manifest-output", str(path)]
        task_cli.prepare_task_images(task_cli.parse_args([*options, "--dry-run"]))
        services = json.loads(path.read_text())["services"]
        bindings = [
            {"state": "ready", "tags": [service["image"]["tag"]], "updated": 1,
             "digest": "sha256:" + ("a" if name == "main" else "b") * 64}
            for name, service in services.items()
        ]
        with (
            patch.object(registry.RegistryClient, "runfield_bindings", return_value=bindings),
            patch.object(registry.subprocess, "run", side_effect=AssertionError("no local tools")),
        ):
            result = task_cli.prepare_task_images(task_cli.parse_args([*options, "--require-prebuilt"]))
        env = object.__new__(RunfieldSandboxEnvironment)
        env._image_ref_override = result.main_image_ref
        env._bundle_manifest_path = str(path)
        env.environment_dir = self.task / "environment"
        self.assertTrue(env._image_ref.endswith("a" * 64))
        env.environment_dir = self.task / "tests"
        self.assertTrue(env._image_ref.endswith("b" * 64))

    def test_ambiguous_manifest_upload_waits_for_fresh_conversion(self):
        target = registry.RegistryTarget("registry.example", "sample", "task")
        publisher = registry.SkopeoPublisher(target, "", "", tls_verify=False)
        self.addCleanup(publisher.close)
        old = {"state": "ready", "tags": ["main"], "digest": "sha256:" + "c" * 64}
        pending = {"state": "converting", "tags": [], "digest": DIGEST}
        ready = {"state": "ready", "tags": ["main"], "digest": DIGEST}
        for error in ("502 Bad Gateway", "503", "504", "timed out"):
            with (
                self.subTest(error=error),
                patch.object(registry, "ensure_runfield_layer_limit", return_value=Path("image.tar")),
                patch.object(publisher, "_run", side_effect=RuntimeError("writing manifest: " + error)),
                patch.object(registry.time, "sleep"),
                patch.object(registry.RegistryClient, "runfield_bindings", side_effect=[
                    [old], HTTPError("http://registry.example", 503, "", {}, None),
                    [old, pending], [ready],
                ]),
            ):
                result = publisher.copy("image.tar", "registry.example/sample/task:main", source_is_archive=True)
                self.assertEqual(result["artifact_digest"], DIGEST)

    def test_conversion_failed_or_unrelated_tag_is_never_success(self):
        target = registry.RegistryTarget("registry.example", "sample", "task")
        client = registry.RegistryClient(target, None)
        for state, reason in (("failed", "failed"), ("ready", "timed out")):
            row = {"state": state, "tags": [] if state == "failed" else ["unrelated"], "digest": DIGEST}
            with (
                patch.object(client, "runfield_bindings", return_value=[row]),
                self.assertRaisesRegex(RuntimeError, reason),
            ):
                client.wait_for_conversion("main", [], timeout=0)
