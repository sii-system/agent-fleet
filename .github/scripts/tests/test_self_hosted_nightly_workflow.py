import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml
from workflow_helpers import step_script

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "harbor-self-hosted-nightly.yml"
SELECTOR = ROOT / ".github" / "scripts" / "harbor_nightly_select.py"

SPEC = importlib.util.spec_from_file_location("harbor_nightly_select", SELECTOR)
assert SPEC and SPEC.loader
selector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(selector)


class FakeTaskId:
    def __init__(self, name, ref="sha256:cpu"):
        self.name = name
        self.ref = ref

    def get_name(self):
        return self.name


class FakeClient:
    async def get_dataset_metadata(self, _benchmark):
        return SimpleNamespace(
            task_ids=[FakeTaskId("publisher/task-a"), FakeTaskId("publisher/task-b")],
            dataset_version_id="dataset-version",
        )


class FakeRegistryQuery:
    def __init__(self, rows):
        self.rows = rows

    def table(self, _name):
        return self

    def select(self, _columns):
        return self

    def eq(self, _column, _value):
        return self

    def order(self, _column):
        return self

    def range(self, start, end):
        self.page = self.rows[start:end + 1]
        return self

    async def execute(self):
        return SimpleNamespace(data=self.page)


class FakeRandom:
    def sample(self, values, count):
        self.count = count
        return values[:count]


class SelectorTest(unittest.TestCase):
    def test_reads_local_task_lists(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            task_list = root / selector.LOCAL_TASK_LISTS["seta"]
            task_list.parent.mkdir(parents=True)
            task_list.write_text(
                "# comment\ntask-a\ntask-b\ntask-a\n", encoding="utf-8"
            )
            self.assertEqual(selector.task_names(root, "seta"), ["task-a", "task-b"])

    def test_reads_harbor_machine_metadata(self):
        with mock.patch.object(selector, "registry_gpu_task_refs", return_value=set()):
            self.assertEqual(
                selector.registry_task_names("publisher/dataset", FakeClient),
                ["publisher/task-a", "publisher/task-b"],
            )

    def test_filters_gpu_requirements_and_keeps_cpu_tasks_from_mixed_benchmarks(self):
        tasks = [FakeTaskId(f"publisher/task-{i}", f"sha256:{i}") for i in range(20)]
        tasks[5].name = "publisher/gpu-parser-on-cpu"
        rows = [
            {"task_version": {"content_hash": str(i), "gpus": 1 if i < 5 else None}}
            for i in range(20)
        ]
        rows[5]["task_version"]["gpus"] = 0
        metadata = SimpleNamespace(task_ids=tasks, dataset_version_id="dataset-version")
        client = SimpleNamespace(get_dataset_metadata=mock.AsyncMock(return_value=metadata))
        with (
            mock.patch(
                "harbor.registry.client.package.PackageDatasetClient", return_value=client
            ),
            mock.patch(
                "harbor.auth.client.create_authenticated_client",
                return_value=FakeRegistryQuery(rows),
            ),
        ):
            selected = selector.select_tasks(Path("."), "publisher/dataset", FakeRandom())
            self.assertEqual(selected, [task.name for task in tasks[5:]])
            with self.assertRaisesRegex(ValueError, "require GPUs: publisher/task-0"):
                selector.requested_tasks(Path("."), "publisher/dataset", "publisher/task-0")

    def test_gpu_filter_reads_all_metadata_pages(self):
        tasks = [FakeTaskId(f"publisher/task-{i}", f"sha256:{i}") for i in range(3)]
        rows = [
            {"task_version": {"content_hash": str(i), "gpus": 2 if i == 2 else 0}}
            for i in range(3)
        ]
        metadata = SimpleNamespace(task_ids=tasks, dataset_version_id="dataset-version")
        client = SimpleNamespace(get_dataset_metadata=mock.AsyncMock(return_value=metadata))
        with (
            mock.patch.object(selector, "REGISTRY_PAGE_SIZE", 2),
            mock.patch(
                "harbor.auth.client.create_authenticated_client",
                return_value=FakeRegistryQuery(rows),
            ),
        ):
            self.assertEqual(
                selector.registry_task_names("publisher/dataset", lambda: client),
                [task.name for task in tasks[:2]],
            )

    def test_gpu_metadata_failure_stops_selection(self):
        with (
            mock.patch.object(selector, "registry_gpu_task_refs", side_effect=RuntimeError("offline")),
            self.assertRaisesRegex(RuntimeError, "unable to read Harbor metadata"),
        ):
            selector.registry_task_names("publisher/dataset", FakeClient)

    def test_selects_twenty_unique_tasks(self):
        available = [f"task-{index}" for index in range(20)]
        randomizer = FakeRandom()
        with mock.patch.object(selector, "task_names", return_value=available):
            selected = selector.select_tasks(Path("."), "seta", randomizer)
        self.assertEqual(len(selected), 20)
        self.assertEqual(len(set(selected)), 20)
        self.assertEqual(randomizer.count, 20)

    def test_selects_all_remaining_tasks_when_fewer_than_twenty_are_eligible(self):
        available = [f"task-{index}" for index in range(19)]
        with mock.patch.object(selector, "task_names", return_value=available):
            self.assertEqual(
                selector.select_tasks(Path("."), "seta", FakeRandom()), available
            )

    def test_rejects_benchmarks_with_no_eligible_tasks(self):
        with (
            mock.patch.object(selector, "task_names", return_value=[]),
            self.assertRaisesRegex(RuntimeError, "no selectable tasks"),
        ):
            selector.select_tasks(Path("."), "seta", FakeRandom())

    def test_explicit_replay_preserves_order_and_removes_duplicates(self):
        with mock.patch.object(selector, "task_names", return_value=["task-a", "task-b"]):
            self.assertEqual(
                selector.requested_tasks(Path("."), "seta", " task-b,task-a,task-b "),
                ["task-b", "task-a"],
            )

    def test_explicit_replay_rejects_invalid_or_excess_tasks(self):
        for tasks in ("unknown", ",,", ",".join(f"task-{i}" for i in range(21))):
            with self.subTest(tasks=tasks), mock.patch.object(
                selector, "task_names", return_value=["task-a"]
            ), self.assertRaises(ValueError):
                selector.requested_tasks(Path("."), "seta", tasks)


class WorkflowTest(unittest.TestCase):
    def step_script(self, name):
        return step_script(WORKFLOW, name)

    def test_cleanup_uses_the_pre_build_output_even_if_trials_never_start(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        self.assertIn("harbor-self-hosted-nightly-runfield", workflow["concurrency"]["group"])
        jobs = workflow["jobs"]
        prepare = jobs["prepare"]
        ids = [step.get("id") for step in prepare["steps"]]
        self.assertLess(ids.index("select"), ids.index("build"))
        self.assertEqual(prepare["outputs"]["project"], "${{ steps.select.outputs.project }}")
        benchmark = jobs["benchmark"]
        self.assertEqual(benchmark["needs"], "prepare")
        self.assertIn("container", benchmark["runs-on"])
        self.assertIn("needs.prepare.result == 'skipped'", benchmark["if"])
        self.assertIn("!cancelled()", benchmark["if"])
        cleanup = jobs["cleanup-images"]
        self.assertCountEqual(cleanup["needs"], ["prepare", "benchmark"])
        self.assertIn("needs.prepare.outputs.project != ''", cleanup["if"])
        self.assertNotIn("success()", cleanup["if"])
        delete = cleanup["steps"][-1]
        self.assertEqual(delete["env"]["PROJECT"], "${{ needs.prepare.outputs.project }}")
        args = delete["run"].split()
        self.assertIn("--delete-artifacts", args)
        self.assertEqual(args[args.index("--project") + 1], '"$PROJECT"')
        self.assertEqual(args[args.index("--require-project") + 1], "agent-fleet-nightly")

    def test_dispatch_validates_replay_parameters_before_launch(self):
        script = self.step_script("Select Docker benchmark and tasks")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_python = root / "selector"
            fake_python.write_text(
                '#!/usr/bin/env bash\nset -euo pipefail\n'
                'if [[ "$1" == */runfield_nightly_catalog.py ]]; then exec "$PYTHON" "$@"; fi\n'
                'printf "1\\nrequested-task\\n"\n'
            )
            fake_python.chmod(0o755)
            for benchmark, tasks, expected in (
                ("sierra-research/tau3-bench", "requested-task", 0),
                ("harveyai/lab", "requested-task", 0),
                ("terminal-bench/terminal-bench-2-1", "", 1),
                ("", "requested-task", 1),
            ):
                with self.subTest(benchmark=benchmark, tasks=tasks):
                    output = root / "output"
                    output.write_text("")
                    result = subprocess.run(
                        ["bash", "-c", script],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                        env={
                            **os.environ,
                            "INPUT_AGENT": "claude-code",
                            "INPUT_BENCHMARK": benchmark,
                            "INPUT_TASKS": tasks,
                            "SMITH_DATASET_PATH": str(root / "absent"),
                            "HARBOR_NIGHTLY_PYTHON": str(fake_python),
                            "PYTHON": sys.executable,
                            "BACKEND": "docker",
                            "GITHUB_WORKSPACE": str(ROOT),
                            "GITHUB_OUTPUT": str(output),
                            "RUN_ID": "test-replay",
                        },
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected == 0:
                        self.assertIn(f"benchmark={benchmark}\n", output.read_text())
                        self.assertIn("task_count=1\n", output.read_text())

    def test_selector_survives_checkout_of_an_older_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            control = root / ".github/scripts/harbor_nightly_select.py"
            control.parent.mkdir(parents=True)
            for script in SELECTOR.parent.glob("*.py"):
                shutil.copyfile(script, control.parent / script.name)
            task_file = root / selector.LOCAL_TASK_LISTS["seta"]
            task_file.parent.mkdir(parents=True)
            task_file.write_text("task-a\n")
            (root / ".github/harbor-nightly-benchmarks.txt").write_text("seta\n")
            runner_temp = root / "runner-temp"
            runner_temp.mkdir()
            output = root / "output"
            env = {
                **os.environ, "RUNNER_TEMP": str(runner_temp),
                "BACKEND": "docker", "GITHUB_OUTPUT": str(output),
                "GITHUB_WORKSPACE": str(root), "RUN_ID": "old-revision-test",
                "INPUT_AGENT": "claude-code", "INPUT_BENCHMARK": "seta",
                "INPUT_TASKS": "task-a", "HARBOR_NIGHTLY_PYTHON": sys.executable,
                "SMITH_DATASET_PATH": str(root / "absent"),
            }
            subprocess.run(
                ["bash", "-c", self.step_script("Preserve nightly control scripts")],
                cwd=root, env=env, check=True, capture_output=True,
            )
            control.write_text('raise SystemExit("old selector has no --tasks")\n')
            subprocess.run(
                ["bash", "-c", self.step_script("Restore nightly control scripts")],
                cwd=root, env=env, check=True, capture_output=True,
            )
            result = subprocess.run(
                ["bash", "-c", self.step_script("Select benchmark and tasks")],
                cwd=root, env=env, check=False, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("tasks=task-a\n", output.read_text())

    def test_docker_sample_default_override_and_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            for sample, count in (("", 20), ("3", 3), ("21", None), ("0", None)):
                with self.subTest(sample=sample):
                    output.write_text("")
                    result = subprocess.run(
                        ["bash", "-c", self.step_script("Select Docker benchmark and tasks")],
                        cwd=ROOT, capture_output=True, text=True, check=False,
                        env={
                            **os.environ, "BACKEND": "docker", "INPUT_BENCHMARK": "seta",
                            "INPUT_SAMPLE": sample, "INPUT_TASKS": "", "RUN_ID": "test",
                            "GITHUB_WORKSPACE": str(ROOT), "HARBOR_NIGHTLY_PYTHON": sys.executable,
                            "GITHUB_OUTPUT": str(output),
                        },
                    )
                    if count is None:
                        self.assertNotEqual(result.returncode, 0)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(f"task_count={count}\n", output.read_text())

    def test_runfield_artifact_handoff_queue_gate_and_launch_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = selector.local_task_names(ROOT, "smith")[:12]
            for name in names:
                task = root / "mounted" / name
                task.mkdir(parents=True)
                (task / "task.toml").write_text('[environment]\ndocker_image = "example.invalid/test:v1"\n')
                (task / ".setup").write_text("original")
                (task / ".setup").chmod(0o755)
            builder = root / "offline-builder"
            builder.write_text(
                f"#!{sys.executable}\n"
                "import asyncio, sys\n"
                "sys.path.insert(0, '.github/scripts')\n"
                "import runfield_sync_nightly_images as sync\n"
                "args = sync.parse_args(sys.argv[2:])\n"
                "asyncio.run(sync.materialize(args.benchmark, args.export_dir, tasks=args.tasks, "
                "sample=args.sample, randomize=args.random, project=args.project))\n"
            )
            builder.chmod(0o755)
            output = root / "output"
            prepare_env = yaml.safe_load(WORKFLOW.read_text())["jobs"]["prepare"]["env"]
            env = {
                **os.environ,
                "BACKEND": "runfield", "INPUT_BENCHMARK": "smith", "INPUT_TASKS": "", "INPUT_SAMPLE": "",
                "REQUESTED_WORKERS": "1", "SMITH_DATASET_PATH": str(root / "mounted"), "RUNNER_TEMP": tmp,
                "RUN_ID": "canary-" + "a" * 60, "GITHUB_WORKSPACE": str(ROOT),
                "NIGHTLY_PROJECT": prepare_env["NIGHTLY_PROJECT"], "SELECTION_ARTIFACT": "test",
                "HARBOR_NIGHTLY_PYTHON": sys.executable, "GITHUB_OUTPUT": str(output),
                "DOCKERHUB_MIRROR": "", "BUILDKIT_IMAGE": "", "DATASET_PATH": "",
            }

            def run_step(step):
                output.write_text("")
                res = subprocess.run(
                    ["bash", "-c", self.step_script(step)], cwd=ROOT, env=env,
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                return dict(line.split("=", 1) for line in output.read_text().splitlines())

            def prepare(tasks, sample):
                env.update(INPUT_TASKS=tasks, INPUT_SAMPLE=sample, HARBOR_NIGHTLY_PYTHON=sys.executable)
                plan = run_step("Select benchmark and tasks")
                self.assertEqual(plan["project"], "agent-fleet-nightly")
                env.update({k.upper(): v for k, v in plan.items()}, HARBOR_NIGHTLY_PYTHON=str(builder))
                return run_step("Build and push sampled images")

            self.assertEqual(prepare("", "")["task_count"], "10")
            name = names[0]
            env.update({k.upper(): v for k, v in prepare(name, "21").items()})
            (root / "nightly-input").mkdir()
            (root / "selection.tar").rename(root / "nightly-input/selection.tar")
            (root / "mounted").rename(root / "unmounted")
            fields = run_step("Load trial parameters")
            self.assertLessEqual(len(fields["session_name"].encode()), 40)
            selection = Path(fields["selection_dir"])
            self.assertCountEqual([p.name for p in selection.iterdir()], ["dataset", "project", "tasks.txt"])
            self.assertTrue(os.access(selection / "dataset" / name / ".setup", os.X_OK))

            # Verify worker-queue gate validates selected task names.
            queue = root / "queue" / "claude-code"
            queue.mkdir(parents=True)
            (root / "tasks.txt").write_text(name + "\n")
            (root / "summary.txt").write_text(
                "finished_at: now\nAGENT: claude-code\ntotal: 1\nclaimed: 1\n"
                "remaining: 0\nrunning: 0\ndone: 1\nfailed: 0\n"
            )
            (queue / "failed.txt").touch()
            gate_env = dict(
                os.environ, QUEUE_AGENT="claude-code", BENCHMARK="smith", OUTPUT_PATH=tmp,
                HEALTH_SUMMARY=str(root / "report.md"), HARBOR_STATUS="0", EXPECTED_TASKS="1",
            )
            for task_name, expected in ((name, 0), ("different", 1)):
                (queue / "done.txt").write_text(f"1\t{task_name}\t0.5\t\t/result.json\n")
                res = subprocess.run(
                    ["bash", "-c", self.step_script("Verify sampled tasks completed")],
                    cwd=ROOT, env=gate_env, stdin=subprocess.DEVNULL, capture_output=True, check=False,
                )
                self.assertEqual(res.returncode, expected, res.stderr)

            # Verify foreground Runfield launch propagates exit status without PTY hangs.
            launcher = root / ".github/scripts/runfield_nightly_launch.sh"
            launcher.parent.mkdir(parents=True)
            launcher.write_text('set -euo pipefail\n[[ "$#" == 1 && "$1" == "$SELECTION_DIR" ]]\nexit 17\n')
            output.write_text("")
            res = subprocess.run(
                ["bash", "-c", self.step_script("Run Harbor benchmark")],
                cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
                env={
                    **os.environ, "BACKEND": "runfield", "BENCHMARK": "aime/aime",
                    "API_KEY": "fake-key", "BASE_URL_RAW": "https://gateway.invalid/v1",
                    "OUTPUT_PATH": tmp, "GITHUB_OUTPUT": str(output),
                    "SELECTION_DIR": str(root / "selected tasks"), "SHELL": "/bin/bash",
                },
            )
            self.assertEqual((res.returncode, output.read_text()), (17, "status=17\n"))

    def test_smith_launches_only_sampled_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = root / "script"
            launcher.write_text(
                '#!/usr/bin/env bash\nset -euo pipefail\n'
                'printf "%s\\n" "$*" "$HARBOR_INCLUDE_TASKS" > "$CAPTURE"\n'
            )
            launcher.chmod(0o755)
            capture = root / "capture"
            result = subprocess.run(
                ["bash", "-c", self.step_script("Run Harbor benchmark")],
                cwd=ROOT, capture_output=True, text=True, check=False,
                env={
                    **os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                    "API_KEY": "fake-key", "BASE_URL_RAW": "https://gateway.invalid/v1",
                    "BENCHMARK": "smith", "AGENT": "claude-code", "TOTAL_WORKERS": "10",
                    "HARBOR_INCLUDE_TASKS": "task-a,task-b", "CAPTURE": str(capture),
                    "OUTPUT_PATH": str(root), "GITHUB_OUTPUT": str(root / "output"),
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            captured = capture.read_text()
            self.assertIn("--task task-a\\,task-b", captured)
            self.assertTrue(captured.endswith("\n\n"), captured)

    def test_health_reports_registry_and_smith_failures(self):
        script = self.step_script("Verify sampled tasks completed")
        for benchmark, done, failed, shell_status, expected_status, expected_tasks in (
            ("registry", 20, 0, 0, 0, 20),
            ("registry", 15, 0, 0, 0, 15),
            ("registry", 20, 0, 1, 1, 20),
            ("smith", 20, 0, 0, 0, 20),
            ("smith", 17, 3, 0, 1, 20),
            ("smith", 19, 0, 0, 1, 20),
            ("smith", 20, 0, 1, 1, 20),
            ("smith", 0, 0, 0, 1, 20),
        ):
            with (
                self.subTest(
                    benchmark=benchmark,
                    done=done,
                    failed=failed,
                    shell_status=shell_status,
                ),
                tempfile.TemporaryDirectory() as tmp,
            ):
                output = Path(tmp) / "run"
                output.mkdir()
                (output / "summary.txt").write_text(
                    "status: complete\nharbor_exit_code: 0\n"
                    f"total: {expected_tasks}\ncompleted: {expected_tasks}\nerrored: 0\n"
                )
                if done or failed:
                    queue = output / "queue" / "worker"
                    queue.mkdir(parents=True)
                    (queue / "done.txt").write_text("task\t0\tresult\t\n" * done)
                    (queue / "failed.txt").write_text("task\n" * failed)
                report = Path(tmp) / "health.md"
                result = subprocess.run(
                    ["bash", "-c", script],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                    env={
                        **os.environ,
                        "BENCHMARK": benchmark,
                        "EXPECTED_TASKS": str(expected_tasks),
                        "OUTPUT_PATH": str(output),
                        "HEALTH_SUMMARY": str(report),
                        "HARBOR_STATUS": str(shell_status),
                    },
                )
                self.assertEqual(result.returncode, expected_status, result.stderr)
                self.assertTrue(report.exists(), result.stderr)
                self.assertIn(
                    "PASS" if expected_status == 0 else "FAIL", report.read_text()
                )

    def test_staging_redacts_saved_credentials_and_structured_overrides(self):
        script = self.step_script("Stage and redact artifacts")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.local.env").write_text(
                "EXA_API_KEY=fake-exa-key\n"
                "HARBOR_ANALYZER_API_KEY=fake-analyzer-key\n"
                "HARBOR_FIXER_API_KEY=fake-fixer-key\n"
                'HARBOR_LLM_KWARGS=\'{"api_key":"fake-llm-key"}\'\n'
                'OPENCODE_RUNTIME_SECRETS_JSON=\'{"custom_header":"fake-header-key"}\'\n'
            )
            original = b"fake-exa-key fake-analyzer-key fake-fixer-key fake-llm-key fake-header-key fake-controller-pass"
            output = root / "run"
            output.mkdir()
            (output / "agent.log").write_bytes(original)
            env_file = root / "env"
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
                env={
                    **os.environ,
                    "GITHUB_WORKSPACE": tmp,
                    "RUNNER_TEMP": tmp,
                    "OUTPUT_PATH": str(output),
                    "GITHUB_ENV": str(env_file),
                    "API_KEY": "fake-primary-key",
                    "OPIK_API_KEY": "",
                    "RUNFIELD_PASSWORD": "fake-controller-pass",
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            staged = Path(env_file.read_text().strip().split("=", 1)[1])
            self.assertEqual(
                (staged / "agent.log").read_bytes(), b"*** *** *** *** *** ***"
            )
            self.assertEqual((output / "agent.log").read_bytes(), original)

    def test_summary_renderer_failure_falls_back_to_health(self):
        script = self.step_script("Publish run summary")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "summary.md").write_bytes(b"invalid utf8: \xff")
            health = root / "health.md"
            health.write_text("Validation: PASS\n")
            summary = root / "published.md"
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
                env={
                    **os.environ,
                    "HEALTH_SUMMARY": str(health),
                    "JOB_STATUS": "success",
                    "GATE_OUTCOME": "success",
                    "STAGING_OUTCOME": "success",
                    "STAGED_ARTIFACTS": tmp,
                    "ARTIFACT_OUTCOME": "success",
                    "ARTIFACT_URL": "https://example.com/artifact",
                    "RUN_URL": "https://example.com/run",
                    "GITHUB_STEP_SUMMARY": str(summary),
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Validation: PASS", summary.read_text())
            self.assertNotIn("<details>", summary.read_text())


if __name__ == "__main__":
    unittest.main()
