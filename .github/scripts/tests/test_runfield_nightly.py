"""Exercise nightly selection, bounded exports, sync handoff and launch offline."""

import asyncio
import csv
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import tomllib

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import runfield_download as download
import runfield_nightly_catalog as catalog
import runfield_proxy as proxy
import runfield_sync_nightly_images as sync
from harbor_nightly_session import session_name
from workflow_helpers import step_script

from Agents.utils.common.Harbor.task_image_manager import task_cli


def task(name):
    return SimpleNamespace(name=name, ref="sha256:" + name, get_name=lambda: "org/" + name)


def driver_options(command):
    fields = next(csv.reader([command[command.index("--driver-opt") + 1]]))
    return dict(field.split("=", 1) for field in fields)


class ExportTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_download_retries_cleanly_validates_names_and_sanitizes_socks(self):
        import httpx

        async def fetch_meta(dataset):
            with httpx.Client():
                return dataset

        with (
            patch.dict(os.environ, {"ALL_PROXY": "socks5h://proxy.example"}, clear=True),
            patch.object(proxy, "find_spec", return_value=None),
            patch(
                "harbor.registry.client.package.PackageDatasetClient.get_dataset_metadata",
                side_effect=fetch_meta,
            ),
        ):
            _, result = await download.dataset_metadata("aime/aime")
            self.assertEqual(result, "aime/aime")
            self.assertNotIn("ALL_PROXY", os.environ)

        tasks = [task("one"), task("two"), task("three")]
        self.assertEqual(download.select_ids(tasks, "org/two,one"), [tasks[1], tasks[0]])
        for values, selection in (
            (tasks, "wrong/one"), (tasks, "absent"),
            ([task("..")], ""), ([task("one"), task("one")], ""),
        ):
            with self.assertRaises(ValueError):
                download.select_ids(values, selection)

        metadata = SimpleNamespace(
            task_ids=[task(n) for n in ("d", "c", "b", "a")], dataset_version_id="fixed", files=[]
        )
        batches = []
        registry = SimpleNamespace(download_dataset_files=AsyncMock())

        async def fetch(*, task_ids, output_dir, export):
            self.assertTrue(export)
            self.assertEqual(list(output_dir.iterdir()), [])
            batches.append([t.name for t in task_ids])
            for t in task_ids:
                folder = output_dir / t.name
                folder.mkdir()
                if len(batches) == 1:
                    raise ConnectionResetError()
                (folder / "task.toml").write_text("[environment]")

        with (
            patch("harbor.tasks.client.TaskClient.download_tasks", side_effect=fetch),
            patch.object(asyncio, "sleep"),
            patch.object(catalog, "dataset_metadata", return_value=(registry, metadata)),
            patch.object(catalog, "registry_gpu_task_refs", return_value={"sha256:d"}),
        ):
            names = await catalog.materialize("aime/aime", self.output, sample=3, batch_size=2)
        self.assertEqual(names, ["a", "b", "c"])
        self.assertEqual(batches, [["a", "b"], ["a", "b"], ["c"]])
        self.assertEqual((self.output / "tasks.txt").read_text(), "a\nb\nc\n")
        self.assertEqual((self.output / "project").read_text(), "agent-fleet-nightly\n")

    async def test_smith_and_legacy_filtering_and_docker_only_rejection(self):
        root = self.output / "smith"
        for name in ("a", "b", "c"):
            (root / name / "environment").mkdir(parents=True)
            (root / name / "task.toml").write_text(
                "[environment]\ngpus = " + ("1" if name == "c" else "0")
            )
        (root / "a/environment/docker-compose.yml").touch()
        with (
            patch.object(catalog, "local_task_names", return_value=["missing", "a", "b", "c"]),
            patch.dict(os.environ, {"SMITH_DATASET_PATH": str(root)}),
        ):
            names = await catalog.materialize("smith", self.output / "selection", sample=2)
            self.assertEqual(names, ["b"])
            self.assertTrue((self.output / "selection/dataset/b/task.toml").is_file())
            for bad in ("a", "b,missing"):
                with self.assertRaises(ValueError):
                    await catalog.materialize("smith", None, tasks=bad)

        metadata = SimpleNamespace(task_ids=[task(n) for n in ("0", "973", "unknown")])
        with patch.object(catalog, "dataset_metadata", return_value=(None, metadata)):
            self.assertEqual(await catalog.materialize("seta", None), ["0"])

        for name in ("datacurve/deep-swe", "datacurve/deep-swe-1-1"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "backend=docker"):
                await catalog.materialize(name, None, tasks="abs")


class NightlyTest(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_catalog_exclusions_and_workflow_random_pools(self):
        replay_only = {
            "harveyai/lab", "abundant/swe-marathon", "snorkel-ai/senior-swe-bench-v2026.06",
            "orca-bench/orca-bench",
        }
        docker_only = {
            "datacurve/deep-swe", "datacurve/deep-swe-1-1", "sierra-research/tau3-bench",
            "android-bench/android-bench",
        }
        with patch.dict(os.environ, {"SMITH_DATASET_PATH": str(self.output / "absent")}, clear=True):
            with redirect_stdout(io.StringIO()) as out:
                catalog.main(["--list"])
            runfield = set(out.getvalue().splitlines())
            self.assertFalse(runfield & (replay_only | docker_only | {"smith"}))
            self.assertIn("scale-ai/swe-atlas-qna", runfield)

            with redirect_stdout(io.StringIO()) as out:
                catalog.main(["--list", "--include-replay"])
            replay_list = out.getvalue().splitlines()
            self.assertIn("harveyai/lab", replay_list)
            self.assertNotIn("datacurve/deep-swe-1-1", replay_list)
            self.assertNotIn("orca-bench/orca-bench", replay_list)

            workflow = SCRIPTS.parent / "workflows/harbor-self-hosted-nightly.yml"
            for backend, step in (
                ("runfield", "Select benchmark and tasks"),
                ("docker", "Select Docker benchmark and tasks"),
            ):
                script = 'shuf() { tee "$POOL" | grep -Fx seta; }\n' + step_script(workflow, step)
                pool = self.output / backend
                env = {
                    **os.environ, "BACKEND": backend, "HARBOR_NIGHTLY_PYTHON": sys.executable,
                    "GITHUB_WORKSPACE": str(catalog.ROOT), "GITHUB_OUTPUT": str(self.output / "out"),
                    "POOL": str(pool), "RUN_ID": "test", "NIGHTLY_PROJECT": "agent-fleet-nightly",
                    "SELECTION_ARTIFACT": "selection",
                }
                with self.subTest(backend=backend):
                    subprocess.run(["bash", "-c", script], cwd=catalog.ROOT, env=env, check=True)
                    candidates = set(pool.read_text().splitlines())
                    self.assertEqual(candidates, runfield if backend == "runfield" else runfield | docker_only)
                    self.assertFalse(candidates & replay_only)

    def test_socks_sanitization_redacts_secrets_and_keeps_usable_socks(self):
        socks = "socks5h://fake:private@proxy.example:7890"
        with (
            patch.dict(os.environ, {"ALL_PROXY": socks, "all_proxy": "SOCKS5://host"}, clear=True),
            patch.object(proxy, "find_spec", return_value=None),
            redirect_stderr(io.StringIO()) as log,
        ):
            proxy.sanitize_proxy_env()
            self.assertNotIn("ALL_PROXY", os.environ)
            self.assertNotIn("private", log.getvalue())
        with (
            patch.dict(os.environ, {"ALL_PROXY": socks, "all_proxy": "http://other"}, clear=True),
            patch.object(proxy, "find_spec", return_value=object()),
        ):
            proxy.sanitize_proxy_env()
            self.assertEqual(os.environ["ALL_PROXY"], socks)
            os.environ["https_proxy"] = "http://proxy.example"
            proxy.sanitize_proxy_env()
            self.assertNotIn("ALL_PROXY", os.environ)
            self.assertEqual(os.environ["all_proxy"], "http://other")

    def test_sync_limits_package_sources_and_driver_options(self):
        args = sync.parse_args(["--benchmark", "seta"])
        self.assertEqual((args.sample, args.project), (10, "agent-fleet-nightly"))
        for flags in (
            ["--project", ""], ["--sample", "0"], ["--sample", "21"],
            ["--tasks", ",".join(["a"] * 21)], ["--tasks", "a", "--sample", "1"],
            ["--dry-run", "--export-dir", "tasks"],
        ):
            with self.subTest(flags=flags), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                sync.parse_args(["--benchmark", "seta", *flags])

        with patch.dict(os.environ, sync.manager_environment({}), clear=True):
            cli_args = task_cli.parse_args(["--task-dir", ".", "--project", "test"])
        source = "FROM swebench/example:latest\nFROM python:3.12\n"
        self.assertEqual(
            task_cli.render_build_dockerfile(source, dockerhub_mirror_prefix=cli_args.dockerhub_mirror_prefix),
            source,
        )
        packages = task_cli.package_source_build_args(cli_args, cli_args.build_network)
        self.assertEqual(packages["PIP_INDEX_URL"], "https://pypi.org/simple")
        self.assertEqual(packages["CARGO_REGISTRIES_CRATES_IO_INDEX"], "sparse+https://index.crates.io/")

        overrides = {"HARBOR_TASK_IMAGE_DOCKERHUB_MIRROR_PREFIX": "mirror.example/hub/", "NO_PROXY": "internal"}
        flags = sync.builder_options(overrides, self.output, None, {"HTTP_PROXY": "http://fake:private@host"})
        self.assertNotIn("private", str(flags))
        hub = tomllib.loads(Path(flags[flags.index("--buildkitd-config") + 1]).read_text())["registry"]["docker.io"]
        self.assertEqual(hub["mirrors"], ["mirror.example/hub"])

    def test_sync_builder_cleanup_and_dataset_cli_handoff(self):
        env = {"PATH": os.environ["PATH"], "NO_PROXY": "internal"}
        with (
            patch.object(sync.shutil, "which", return_value="skopeo"),
            patch.object(
                sync.subprocess, "run",
                side_effect=[None, subprocess.CalledProcessError(1, "bootstrap"), None],
            ) as run,
            self.assertRaises(subprocess.CalledProcessError),
            sync.builder(env, self.output, None, {}),
        ):
            self.fail("prebuild started before bootstrap succeeded")
        create, bootstrap, cleanup = [call.args[0] for call in run.call_args_list]
        name = create[create.index("--name") + 1]
        self.assertEqual(bootstrap, ["docker", "buildx", "inspect", "--bootstrap", name])
        self.assertEqual(cleanup, ["docker", "buildx", "rm", name])

        real_run = subprocess.run
        task_dir = self.output / "smith" / "example"
        task_dir.mkdir(parents=True)
        (task_dir / "task.toml").write_text('[environment]\ndocker_image="example.invalid/image:tag"\n')
        selection, cache = self.output / "selection", self.output / "cache"
        booted = set()

        def offline(command, **kwargs):
            if command[0] == "docker":
                if "create" in command:
                    opts = driver_options(command)
                    self.assertEqual(opts["image"], "m.daocloud.io/docker.io/moby/buildkit:buildx-stable-1")
                    self.assertNotIn("--buildkitd-config", command)
                    self.assertTrue({"10.254.73.22", "registry-1.docker.io"}.issubset(opts["env.NO_PROXY"].split(",")))
                elif "--bootstrap" in command:
                    booted.add(command[-1])
                return
            self.assertEqual(command[1], str(sync.MANAGER))
            self.assertIn(kwargs["env"]["BUILDX_BUILDER"], booted)
            self.assertNotIn("all_proxy", kwargs["env"])
            self.assertNotIn("fake-password", command)
            return real_run([*command, "--dry-run"], **kwargs, capture_output=True)

        with (
            patch.dict(
                os.environ,
                {
                    "RUNFIELD_USER": "fake-user", "RUNFIELD_PASSWORD": "fake-password",
                    "SMITH_DATASET_PATH": str(task_dir.parent), "PATH": os.environ["PATH"],
                    "HOME": str(self.output), "all_proxy": "socks5h://proxy.example",
                    "http_proxy": "http://proxy.example", "NO_PROXY": "local",
                },
                clear=True,
            ),
            patch.object(sync, "ensure_project") as ensure,
            patch.object(sync.shutil, "which", return_value="skopeo"),
            patch.object(sync.subprocess, "run", side_effect=offline),
            patch.object(catalog, "local_task_names", return_value=["example"]),
        ):
            self.assertEqual(sync.main([
                "--benchmark", "smith", "--tasks", "example", "--allow-insecure-http",
                "--cache-root", str(cache), "--export-dir", str(selection),
            ]), 0)
        self.assertEqual(ensure.call_args.args[1], "agent-fleet-nightly")
        self.assertTrue(next(cache.glob("runs/*/bundles/example.json")).is_file())

    def test_launch_script_and_session_name_bounds(self):
        directory = "/tmp/" + "z" * 50
        run = "rf-w3a-swe-rebench-swe-rebench-leaderboard-20261214T145421Z"
        with patch.dict(os.environ, {"ZELLIJ_SOCKET_DIR": directory}):
            self.assertEqual(session_name("rf-canary"), "rf-canary")
            short = session_name(run)
            self.assertEqual(session_name(short), short)
            self.assertNotEqual(short, session_name(run + "-2"))
            self.assertLess(len(os.fsencode(f"{directory}/contract_version_1/{short}")), 108)

        (self.output / "dataset").mkdir()
        (self.output / "tasks.txt").write_text("one\ntwo\n")
        (self.output / "project").write_text("agent-fleet-nightly\n")
        result = subprocess.run(
            ["bash", str(SCRIPTS / "runfield_nightly_launch.sh"), str(self.output), "--dry-run"],
            cwd=catalog.ROOT,
            env={
                "PATH": os.environ["PATH"], "HOME": str(self.output), "BENCHMARK": "aime/aime",
                "RUNFIELD_USER": "fake-user", "RUNFIELD_PASSWORD": "fake-pass",
                "ALL_PROXY": "socks5h://fake:private@host", "http_proxy": "http://proxy.example",
                "RUNFIELD_TOOLKITS": '["10.254.73.22:8080/tools/claude-code@sha256:' + "a" * 64 + '"]',
            },
            capture_output=True, text=True, check=True,
        )
        self.assertIn(f"DATASET_PATH={self.output}/dataset", result.stdout)
        self.assertIn(r"FLEET_TASKS=one\,two", result.stdout)
        self.assertNotIn("fake-pass", result.stdout + result.stderr)
        self.assertNotIn("private@host", result.stdout + result.stderr)
