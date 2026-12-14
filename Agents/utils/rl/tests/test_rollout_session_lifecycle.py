"""Admission and idle cleanup of per-submission rollout sessions."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from Agents.utils.rl import rollout_remote_harbor as listener


class SessionLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        dataset = root / "dataset"
        (dataset / "task").mkdir(parents=True)
        (dataset / "task" / "task.yaml").write_text("instruction: test\n")
        self.enterContext(mock.patch.dict(os.environ, {
            "RL_DATASET_ROOTS": "", "RL_JOB_ZELLIJ_IDLE_TTL_SEC": "",
        }))
        os.environ.pop("RL_JOB_ZELLIJ_START_TIMEOUT", None)
        self.enterContext(mock.patch.multiple(
            listener, JOB_QUEUE_ROOT=root / "jobs", DEFAULT_DATASET_NAME="seta",
            DEFAULT_DATASET_ROOT=dataset, DEFAULT_DISABLED_TASK_IDS="", TRACE_LOG=root / "trace.jsonl",
            JOB_ZELLIJ_READY={}, JOB_ZELLIJ_QUEUE_DIRS={}, JOB_ZELLIJ_LAST_ACTIVITY={},
        ))
        self.queue = listener._queue_for_submission("job")
        self.session = listener._submission_session_name("job", "seta")
        self.request = {"task_id": "task", "ray_submission_id": "job"}
        self.delete = self.enterContext(mock.patch.object(
            listener.subprocess, "run", return_value=subprocess.CompletedProcess([], 0),
        ))
        self.helper = self.enterContext(mock.patch.object(listener, "_run_helper", return_value=(0, "", "")))
        listener._ensure_submission_zellij("job", "seta", self.queue, "model", "job")
        listener.JOB_ZELLIJ_LAST_ACTIVITY[self.session] = 0

    def trial_handler(self, request):
        body = json.dumps(request).encode()
        handler = object.__new__(listener.Handler)
        handler.path = "/run_trial"
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler._send_json = mock.Mock()
        return handler

    def test_parallel_cached_probes_pin_session_until_queue_publication(self) -> None:
        probes = threading.Barrier(2, timeout=5)
        both_ready = threading.Barrier(3, timeout=5)
        publish = threading.Event()
        ensure = listener._ensure_submission_zellij

        def probe(name):
            probes.wait()
            return name == self.session

        def pause_before_publish(*args):
            session = ensure(*args)
            both_ready.wait()
            self.assertTrue(publish.wait(5))
            return session

        self.enterContext(mock.patch.object(listener, "_zellij_session_exists", probe))
        self.enterContext(mock.patch.object(listener, "_ensure_submission_zellij", pause_before_publish))
        self.enterContext(mock.patch.object(listener, "_wait_result", return_value={"ok": True}))
        with ThreadPoolExecutor(max_workers=3) as pool:
            admissions = [
                pool.submit(self.trial_handler(dict(self.request, request_id=str(i))).do_POST)
                for i in range(2)
            ]
            try:
                both_ready.wait()
                sweep = pool.submit(listener._evict_idle_submission_sessions, idle_ttl_sec=1)
                self.assertEqual(sweep.result(timeout=3), [])
                self.delete.assert_not_called()
            finally:
                publish.set()
            for admission in admissions:
                admission.result(timeout=5)
        self.assertEqual(len(list((self.queue / "pending").glob("*.json"))), 2)
        self.assertFalse(listener.JOB_ZELLIJ_ADMISSIONS)
        self.helper.assert_called_once()

    def test_sibling_dataset_admission_pins_idle_session_sharing_submission_queue(self) -> None:
        other_dataset = listener.DEFAULT_DATASET_ROOT.parent / "other-dataset"
        (other_dataset / "task").mkdir(parents=True)
        (other_dataset / "task" / "task.yaml").write_text("instruction: other\n")
        ready = threading.Event()
        release = threading.Event()
        other_session = listener._submission_session_name("job", "other")
        self.assertNotEqual(other_session, self.session)

        def pause_other_admission(*args):
            ready.set()
            self.assertTrue(release.wait(5))
            return other_session

        with (
            mock.patch.dict(os.environ, {"RL_DATASET_ROOTS": f"other={other_dataset}"}),
            mock.patch.object(listener, "_ensure_submission_zellij", pause_other_admission),
            mock.patch.object(listener, "_wait_result", return_value={"ok": True}),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            handler = self.trial_handler({**self.request, "dataset_name": "other", "request_id": "req-other"})
            admission = pool.submit(handler.do_POST)
            try:
                self.assertTrue(ready.wait(5))
                # Idle session A shares the same submission queue as dataset B's admission.
                self.assertEqual(listener._evict_idle_submission_sessions(idle_ttl_sec=1), [])
                self.delete.assert_not_called()
            finally:
                release.set()
            admission.result(timeout=5)

        self.assertFalse(listener.JOB_ZELLIJ_ADMISSIONS)
        for pending in (self.queue / "pending").glob("*.json"):
            pending.unlink()
        self.assertEqual(listener._evict_idle_submission_sessions(idle_ttl_sec=1), [self.session])

    def test_concurrent_stale_probes_only_restart_once(self) -> None:
        probes = threading.Barrier(2, timeout=5)
        probed = threading.local()
        restored = threading.Event()

        def probe(name):
            if not getattr(probed, "once", False):
                probed.once = True
                probes.wait()
                return False
            return restored.is_set()

        def restart(*args, **kwargs):
            restored.set()
            return 0, self.session, ""

        self.helper.reset_mock()
        self.helper.side_effect = restart
        with mock.patch.object(listener, "_zellij_session_exists", probe), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(listener._ensure_submission_zellij, "job", "seta", self.queue, "model", "job")
                for _ in range(2)
            ]
            self.assertEqual([f.result() for f in futures], [self.session, self.session])
        self.helper.assert_called_once()

    def test_sweep_after_worker_finishes_waits_for_listener_to_return_result(self) -> None:
        handler = self.trial_handler(self.request)
        sweep_results = []

        def wait_for_result(path, timeout):
            pending = self.queue / "pending" / path.name
            pending.rename(path)
            listener.JOB_ZELLIJ_LAST_ACTIVITY[self.session] = 0
            sweep_results.append(listener._evict_idle_submission_sessions(idle_ttl_sec=1))
            return {"ok": True}

        with (
            mock.patch.object(listener, "_zellij_session_exists", return_value=True),
            mock.patch.object(listener, "_wait_result", wait_for_result),
        ):
            handler.do_POST()
        handler._send_json.assert_called_once_with(200, {"ok": True})
        self.assertEqual(sweep_results, [[]])
        self.assertFalse(listener.JOB_ZELLIJ_ADMISSIONS)
        self.assertEqual(listener._evict_idle_submission_sessions(idle_ttl_sec=60), [])
        self.assertEqual(listener._evict_idle_submission_sessions(time.monotonic() + 65, 60), [self.session])

    def test_failed_admission_releases_reservation_without_teardown(self) -> None:
        self.helper.reset_mock()
        for failure in (
            subprocess.TimeoutExpired("zellij", 5),
            subprocess.CompletedProcess(["zellij"], 1, stdout="", stderr="ipc busy"),
        ):
            with self.subTest(failure=type(failure).__name__):
                handler = self.trial_handler(self.request)
                if isinstance(failure, Exception):
                    self.delete.side_effect = failure
                else:
                    self.delete.side_effect = None
                    self.delete.return_value = failure
                handler.do_POST()
                self.assertEqual(handler._send_json.call_args.args[0], 500)
                self.assertFalse(listener.JOB_ZELLIJ_ADMISSIONS)
                self.assertIn(self.session, listener.JOB_ZELLIJ_READY)
                self.helper.assert_not_called()

        self.delete.side_effect = None
        self.delete.return_value = subprocess.CompletedProcess([], 0)
        self.assertEqual(listener._evict_idle_submission_sessions(idle_ttl_sec=1), [self.session])

    def test_reaper_skips_inflight_and_retries_failed_teardown(self) -> None:
        self.assertEqual(listener._evict_idle_submission_sessions(), [])
        self.assertEqual(self.helper.call_args.kwargs["timeout"], 155.0)
        self.assertFalse(self.delete.called)
        for directory in ("pending", "active", "results"):
            (self.queue / directory).mkdir(parents=True)
        path = self.queue / "pending" / "req.json"
        path.write_text("{}")
        now = time.monotonic() + 100
        for directory in ("pending", "active"):
            path = path.rename(self.queue / directory / path.name)
            self.assertEqual(listener._evict_idle_submission_sessions(now, 1), [])
            self.delete.assert_not_called()

        result = path.rename(self.queue / "results" / path.name)
        self.delete.side_effect = [subprocess.TimeoutExpired("zellij", 10), subprocess.CompletedProcess([], 0)]
        self.assertEqual(listener._evict_idle_submission_sessions(now, 1), [])
        self.assertIn(self.session, listener.JOB_ZELLIJ_READY)
        self.assertEqual(listener._evict_idle_submission_sessions(now, 1), [self.session])
        self.assertTrue(result.exists())
        self.assertFalse(listener.JOB_ZELLIJ_READY)
        self.assertFalse(listener.JOB_ZELLIJ_LAST_ACTIVITY)
        self.assertFalse(listener.JOB_ZELLIJ_QUEUE_DIRS)

    def test_only_confirmed_absence_releases_cached_session_after_delete_error(self) -> None:
        self.delete.side_effect = [
            subprocess.CompletedProcess([], 2, stderr="permission denied"),
            subprocess.CompletedProcess([], 2, stderr=f'Session: "{self.session}" not found.\n'),
        ]
        self.assertEqual(listener._evict_idle_submission_sessions(idle_ttl_sec=1), [])
        self.assertIn(self.session, listener.JOB_ZELLIJ_READY)
        self.assertEqual(listener._evict_idle_submission_sessions(idle_ttl_sec=1), [self.session])
        self.assertEqual(listener._evict_idle_submission_sessions(idle_ttl_sec=1), [])
        self.assertFalse(listener.JOB_ZELLIJ_READY)

    def test_periodic_sweep_needs_no_incoming_requests(self) -> None:
        stop = mock.Mock()
        stop.wait.side_effect = [False, True]
        listener._reap_idle_sessions(stop, 1)
        self.delete.assert_called_once()

    def test_cleanup_endpoint(self) -> None:
        def post(body):
            handler = object.__new__(listener.Handler)
            handler.path = "/sessions/cleanup"
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler._send_json = mock.Mock()
            handler.do_POST()
            return handler._send_json.call_args.args

        for ttl in (-1, True, "bad", "nan", "inf"):
            with self.subTest(ttl=ttl):
                self.assertEqual(post(json.dumps({"idle_ttl_sec": ttl}).encode())[0], 400)
        self.assertEqual(post(b"")[1]["evicted_count"], 0)
        self.assertEqual(post(b'{"idle_ttl_sec": 1}'), (200, {
            "evicted_sessions": [self.session], "evicted_count": 1, "idle_ttl_sec": 1,
        }))


class EnsureHelperFailureSafetyTest(unittest.TestCase):
    def _base_env(self, root: Path, session_name: str) -> dict[str, str]:
        (root / "env.sh").touch()
        return {
            "PATH": f"{root}:{os.environ['PATH']}",
            "HOME": str(root),
            "OUTPUT_PATH": str(root),
            "HARBOR_SCRIPT_DIR": str(root),
            "HARBOR_NATIVE_CONCURRENCY": "0",
            "RL_WORKERS": "1",
            "RL_JOB_RUNTIME_ROOT": str(root / "runtime"),
            "RL_ZELLIJ_JOB_QUEUE_DIR": str(root / "queue"),
            "RL_ZELLIJ_SESSION_NAME": session_name,
            "RL_JOB_ZELLIJ_READY_TIMEOUT": "2",
        }

    def test_probe_failure_does_not_trigger_teardown(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session_name = "hr-" + "a" * 32
        calls = root / "zellij.log"
        zellij = root / "zellij"
        zellij.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f'printf "%s\\n" "$*" >> "{calls}"\n'
            'if [[ "$1" == "list-sessions" ]]; then echo "ipc failed" >&2; exit 1; fi\n',
            encoding="utf-8",
        )
        zellij.chmod(0o755)
        layout = root / "runtime" / ("session-" + "a" * 32) / f"harbor-rollout-session-{'a' * 32}.kdl"
        layout.parent.mkdir(parents=True)
        layout.write_text("layout {}\n", encoding="utf-8")

        result = subprocess.run(
            [str(listener.SCRIPT_DIR / "ensure_rl_job_zellij.sh"), "job"],
            env=self._base_env(root, session_name),
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        logged = calls.read_text(encoding="utf-8").splitlines()
        self.assertTrue(logged)
        self.assertTrue(all(line.startswith("list-sessions") for line in logged), logged)

    def test_failed_teardown_leaves_no_layout_marker_for_next_admission(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session_name = "hr-" + "b" * 32
        calls = root / "zellij.log"
        zellij = root / "zellij"
        zellij.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f'printf "%s\\n" "$*" >> "{calls}"\n'
            'case "${1:-}" in\n'
            f'  list-sessions) echo "{session_name}" ;;\n'
            "  kill-session|delete-session) exit 124 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        zellij.chmod(0o755)
        layout = root / "runtime" / ("session-" + "b" * 32) / f"harbor-rollout-session-{'b' * 32}.kdl"
        env = self._base_env(root, session_name)

        first = subprocess.run(
            [str(listener.SCRIPT_DIR / "ensure_rl_job_zellij.sh"), "job"],
            env=env, check=False, capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(first.returncode, 0)
        self.assertFalse(layout.exists(), "must not publish layout after failed teardown")

        second = subprocess.run(
            [str(listener.SCRIPT_DIR / "ensure_rl_job_zellij.sh"), "job"],
            env=env, check=False, capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(second.returncode, 0)
        self.assertFalse(layout.exists())


@unittest.skipUnless(sys.platform == "linux", "requires GNU env and util-linux setsid")
class DetachedWorkerTest(unittest.TestCase):
    def test_worker_does_not_inherit_ignored_hangup_from_listener(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "env.sh").touch()
        zellij = root / "zellij"
        zellij.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            'if [[ "$1" == list-sessions && -s "$HOME/hup" ]]; then echo "$RL_ZELLIJ_SESSION_NAME"; fi\n'
        )
        script = root / "script"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import signal\n"
            "from pathlib import Path\n"
            "(Path.home() / 'hup').write_text(str(signal.getsignal(signal.SIGHUP) == signal.SIG_DFL))\n"
        )
        for tool in (zellij, script):
            tool.chmod(0o755)
        env = {
            "PATH": f"{root}:{os.environ['PATH']}", "HOME": str(root), "OUTPUT_PATH": str(root),
            "HARBOR_SCRIPT_DIR": str(root), "HARBOR_NATIVE_CONCURRENCY": "0", "RL_WORKERS": "1",
            "RL_JOB_RUNTIME_ROOT": str(root / "runtime"), "RL_ZELLIJ_JOB_QUEUE_DIR": str(root / "queue"),
            "RL_ZELLIJ_SESSION_NAME": "hr-" + "a" * 32, "RL_JOB_ZELLIJ_READY_TIMEOUT": "5",
        }
        subprocess.run(
            ["nohup", str(listener.SCRIPT_DIR / "ensure_rl_job_zellij.sh"), "job"],
            env=env, check=True, capture_output=True, timeout=10,
        )
        self.assertEqual((root / "hup").read_text(), "True")
