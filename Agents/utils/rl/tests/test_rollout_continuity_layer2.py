"""Unit tests for opt-in Layer 2 rollout pause/quiesce continuity hooks."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RL_DIR = Path(__file__).resolve().parents[1]
if str(RL_DIR) not in sys.path:
    sys.path.insert(0, str(RL_DIR))

import rollout_continuity as continuity  # noqa: E402

HARBOR_SCRIPT = RL_DIR / "rollout_remote_harbor.py"
HARBOR_SPEC = importlib.util.spec_from_file_location("rollout_remote_harbor_l2_test", HARBOR_SCRIPT)
assert HARBOR_SPEC and HARBOR_SPEC.loader
HARBOR_MOD = importlib.util.module_from_spec(HARBOR_SPEC)
HARBOR_SPEC.loader.exec_module(HARBOR_MOD)

VALID_DIGEST = "a" * 64


class Layer2ContinuityHelpersTest(unittest.TestCase):
    def test_disabled_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RL_CONTINUITY_URL", None)
            self.assertFalse(continuity.continuity_enabled())
            self.assertEqual(continuity.check_admission_open(), (True, "DISABLED"))

    def test_invalid_continuity_url_rejected(self) -> None:
        for bad in ("ftp://cpu:18081", "http://cpu:18081/\r\nX-Inject: 1", "not-a-url"):
            with mock.patch.dict(os.environ, {"RL_CONTINUITY_URL": bad}):
                with self.assertRaises(ValueError):
                    continuity.continuity_url()

    def test_validate_continuity_options_and_headers(self) -> None:
        headers = continuity.build_continuity_headers(
            {
                "continuity_job_id": "job-42",
                "policy_checkpoint_digest": VALID_DIGEST,
                "agent_incarnation": 2,
                "pause_mode": "hold",
            },
            {"X-Session-Id": "sess-1", "Proxy-X-Session-Id": "sess-1"},
        )
        self.assertEqual(headers["X-Job-Id"], "job-42")
        self.assertEqual(headers["X-Policy-Digest"], VALID_DIGEST)
        self.assertEqual(headers["X-Agent-Incarnation"], "2")
        self.assertEqual(headers["X-Pause-Mode"], "hold")
        self.assertEqual(headers["X-Session-Id"], "sess-1")

    def test_rejects_malformed_continuity_fields(self) -> None:
        bad_cases = [
            {"continuity_job_id": "../escape"},
            {"policy_checkpoint_digest": "not-sha256"},
            {"agent_incarnation": -1},
            {"agent_incarnation": True},
            {"pause_mode": "invalid"},
        ]
        for case in bad_cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                continuity.validate_continuity_options(case)

    def test_active_budget_freezes_during_pause_and_expires_on_active_time(self) -> None:
        now = 100.0
        paused = 10.0

        def clock() -> float:
            return now

        def status() -> dict[str, object]:
            return {"phase": "PAUSED", "pause_duration": paused}

        budget = continuity.ActiveBudget(status, 30.0, clock=clock)
        self.assertAlmostEqual(budget.remaining(), 30.0)
        # 50s wall time elapses, all 50s are paused -> full 30s active budget remains.
        now += 50.0
        paused += 50.0
        self.assertAlmostEqual(budget.remaining(), 30.0)
        # 20s active work elapses -> 10s left.
        now += 20.0
        self.assertAlmostEqual(budget.remaining(), 10.0)
        # 15s more active work -> expired.
        now += 15.0
        self.assertLessEqual(budget.remaining(), 0.0)

    def test_wait_active_survives_pause_and_times_out_when_active(self) -> None:
        state = {"phase": "PAUSED", "pause_duration": 0.0}

        async def fast_task() -> str:
            await asyncio.sleep(0.05)
            return "ok"

        self.assertEqual(
            asyncio.run(continuity.wait_active(fast_task(), 1.0, lambda: state, poll=0.02)),
            "ok",
        )

        async def slow_task() -> str:
            await asyncio.sleep(5.0)
            return "late"

        with self.assertRaises(TimeoutError):
            asyncio.run(continuity.wait_active(slow_task(), 0.05, lambda: state, poll=0.01))

    def test_extend_sandbox_ttl_retries_transient_throttle(self) -> None:
        calls: list[int] = []
        sleeps: list[float] = []

        def flaky(minutes: int) -> str:
            calls.append(minutes)
            if len(calls) < 3:
                raise RuntimeError("429 throttled")
            return f"extended-{minutes}"

        result = continuity.extend_sandbox_ttl(flaky, 15, attempts=3, backoff=0.5, sleep=sleeps.append)
        self.assertEqual(result, "extended-15")
        self.assertEqual(calls, [15, 15, 15])
        self.assertEqual(sleeps, [0.5, 1.0])


class Layer2HarborServerHooksTest(unittest.TestCase):
    def test_worker_options_validates_continuity_fields(self) -> None:
        req = {
            "continuity_job_id": "job-1",
            "policy_checkpoint_digest": VALID_DIGEST,
            "agent_incarnation": 0,
            "pause_mode": "retry",
        }
        opts = HARBOR_MOD._worker_options(req)
        self.assertEqual(opts["continuity_job_id"], "job-1")
        self.assertEqual(opts["policy_checkpoint_digest"], VALID_DIGEST)
        self.assertEqual(opts["agent_incarnation"], 0)
        self.assertEqual(opts["pause_mode"], "retry")

    def test_enqueue_returns_503_retry_after_when_quiescing(self) -> None:
        body = json.dumps({"task_id": "t1", "ray_submission_id": "sub1"}).encode("utf-8")
        handler = object.__new__(HARBOR_MOD.Handler)
        handler.path = "/run_trial"
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler._send_json = mock.Mock()
        with (
            mock.patch.object(HARBOR_MOD, "_append_trace"),
            mock.patch.object(
                HARBOR_MOD,
                "check_admission_open",
                return_value=(False, "QUIESCING"),
            ),
        ):
            handler.do_POST()
        handler._send_json.assert_called_once()
        status = handler._send_json.call_args.args[0]
        extra = handler._send_json.call_args.kwargs.get("extra_headers")
        self.assertEqual(status, 503)
        self.assertEqual(extra, {"Retry-After": "2"})

    def test_wait_result_uses_pause_adjusted_budget_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result_path = Path(tmp) / "res.json"
            clock_now = [0.0]
            pause_sec = [0.0]
            polls = [0]

            def fake_sleep(_sec: float) -> None:
                polls[0] += 1
                clock_now[0] += 10.0
                if polls[0] <= 2:
                    # 20s wall time spent paused (longer than 5s timeout).
                    pause_sec[0] += 10.0
                else:
                    result_path.write_text(json.dumps({"ok": True, "reward": 1.0}), encoding="utf-8")

            with (
                mock.patch.object(HARBOR_MOD, "continuity_enabled", return_value=True),
                mock.patch.object(
                    HARBOR_MOD,
                    "fetch_continuity_state",
                    side_effect=lambda: {"phase": "PAUSED", "pause_duration": pause_sec[0]},
                ),
                mock.patch.object(continuity.time, "monotonic", side_effect=lambda: clock_now[0]),
                mock.patch.object(HARBOR_MOD.time, "monotonic", side_effect=lambda: clock_now[0]),
                mock.patch.object(HARBOR_MOD.time, "sleep", side_effect=fake_sleep),
            ):
                result = HARBOR_MOD._wait_result(result_path, timeout=5.0)
            self.assertEqual(result, {"ok": True, "reward": 1.0})


if __name__ == "__main__":
    unittest.main()
