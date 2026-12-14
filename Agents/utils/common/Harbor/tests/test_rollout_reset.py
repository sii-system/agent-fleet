"""Run RESET_RUN through start.sh with a private Zellij executable."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

START_SCRIPT = Path(__file__).resolve().parents[1] / "start.sh"


def _minimal_path(*extra_dirs: Path) -> str:
    dirs: list[str] = [str(d) for d in extra_dirs]
    for tool in ("bash", "python3", "flock"):
        resolved = shutil.which(tool)
        if resolved:
            parent = str(Path(resolved).parent)
            if parent not in dirs:
                dirs.append(parent)
    for default_dir in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if default_dir not in dirs:
            dirs.append(default_dir)
    return os.pathsep.join(dirs)


class RolloutResetZellijScopingTest(unittest.TestCase):
    def _write_fake_zellij(self, bin_dir: Path, active_sessions: list[str], log_path: Path) -> None:
        bin_dir.mkdir(parents=True, exist_ok=True)
        sessions_list = "\n".join(active_sessions)
        script = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'case "${1:-}" in\n'
            "  list-sessions)\n"
            f"    cat <<'EOF'\n{sessions_list}\nEOF\n"
            "    ;;\n"
            "  kill-session|delete-session)\n"
            f'    printf "%s\\n" "$*" >> "{log_path}"\n'
            "    ;;\n"
            "esac\n"
        )
        zellij_path = bin_dir / "zellij"
        zellij_path.write_text(script, encoding="utf-8")
        zellij_path.chmod(0o755)

    def _write_noop_rl_server(self, rl_utils_dir: Path) -> None:
        rl_utils_dir.mkdir(parents=True, exist_ok=True)
        server_script = rl_utils_dir / "run_rl_rollout_server.sh"
        server_script.write_text("#!/usr/bin/env bash\nset -euo pipefail\nexit 0\n", encoding="utf-8")
        server_script.chmod(0o755)

    def _reset(self, current: str) -> list[str]:
        owned_dir_digest = "a" * 32
        owned_lock_digest = "b" * 32
        inactive_digest = "c" * 32
        foreign_digest = "d" * 32

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            rl_utils = root / "rl-utils"
            out = root / "out"
            runtime_root = out / "runtime" / "claude-code" / "rl-jobs"
            call_log = root / "zellij-calls.log"
            (root / "home").mkdir()

            (runtime_root / f"session-{owned_dir_digest}").mkdir(parents=True)
            (runtime_root / f"session-{owned_lock_digest}.lock").write_text("", encoding="utf-8")
            (runtime_root / f"session-{inactive_digest}").mkdir(parents=True)
            (runtime_root / "session-not-a-digest").mkdir(parents=True)

            active_sessions = [
                f"hr-{owned_dir_digest}",
                f"hr-{owned_lock_digest}",
                "harbor-rollout-owned",
                f"hr-{foreign_digest}",
                "harbor-rollout-foreign",
                "harbor-tui",
            ]
            self._write_fake_zellij(fake_bin, active_sessions, call_log)
            self._write_noop_rl_server(rl_utils)

            env = {
                "PATH": _minimal_path(fake_bin),
                "HOME": str(root / "home"),
                "AGENT_FLEET_BIN_DIR": str(fake_bin),
                "AGENT_FLEET_PATHS_FILE": str(root / "missing-paths.env"),
                "AGENT_FLEET_RUNTIME_DIR": str(root / "zellij-runtime"),
                "RUN_ID": "rollout-reset-test",
                "ROLLOUT": "1",
                "RESET_RUN": "1",
                "AGENT": "claude-code",
                "MODEL": "fake-model",
                "BASE_URL": "https://gateway.example.invalid",
                "API_KEY": "fake-key",
                "OUTPUT_PATH": str(out),
                "RL_UTILS_DIR": str(rl_utils),
                "RL_JOB_RUNTIME_ROOT": str(runtime_root),
                "RL_ZELLIJ_SESSION_NAME": "harbor-rollout-owned",
                "ZELLIJ_SESSION_NAME": current,
                "HARBOR_MONITOR_ENABLED": "0",
                "HARBOR_ONLINE_ANALYSIS": "0",
            }
            proc = subprocess.run(
                ["bash", str(START_SCRIPT), "true"],
                check=False,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)

            return call_log.read_text(encoding="utf-8").splitlines()

    def test_reset_spares_foreign_and_non_rollout_sessions(self) -> None:
        for ambient in ("hr-" + "d" * 32, "harbor-tui", "harbor-rollout-foreign"):
            with self.subTest(ambient=ambient):
                self.assertEqual(self._reset(ambient), self._calls(["hr-" + "a" * 32, "hr-" + "b" * 32, "harbor-rollout-owned"]))

    def test_reset_stops_current_session_last(self) -> None:
        current = "hr-" + "a" * 32
        self.assertEqual(self._reset(current), self._calls(["hr-" + "b" * 32, "harbor-rollout-owned", current]))

    def test_failed_reset_preserves_ownership_markers_for_retry_and_spares_foreign(self) -> None:
        owned_digest = "a" * 32
        foreign_digest = "d" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            rl_utils = root / "rl-utils"
            out = root / "out"
            runtime_root = out / "runtime" / "claude-code" / "rl-jobs"
            call_log = root / "zellij-calls.log"
            fail_once = root / "fail-delete-once"
            fail_once.write_text("1", encoding="utf-8")
            (root / "home").mkdir()
            marker = runtime_root / f"session-{owned_digest}"
            marker.mkdir(parents=True)

            fake_bin.mkdir(parents=True, exist_ok=True)
            zellij_path = fake_bin / "zellij"
            zellij_path.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'case "${1:-}" in\n'
                "  list-sessions)\n"
                f"    printf 'hr-{owned_digest}\\nhr-{foreign_digest}\\n'\n"
                "    ;;\n"
                "  delete-session)\n"
                f'    printf "%s\\n" "$*" >> "{call_log}"\n'
                f'    if [[ -f "{fail_once}" ]]; then\n'
                f'      rm -f "{fail_once}"\n'
                '      echo "ipc busy" >&2\n'
                "      exit 1\n"
                "    fi\n"
                "    ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            zellij_path.chmod(0o755)
            self._write_noop_rl_server(rl_utils)

            env = {
                "PATH": _minimal_path(fake_bin),
                "HOME": str(root / "home"),
                "AGENT_FLEET_BIN_DIR": str(fake_bin),
                "AGENT_FLEET_PATHS_FILE": str(root / "missing-paths.env"),
                "AGENT_FLEET_RUNTIME_DIR": str(root / "zellij-runtime"),
                "RUN_ID": "rollout-reset-retry",
                "ROLLOUT": "1",
                "RESET_RUN": "1",
                "AGENT": "claude-code",
                "MODEL": "fake-model",
                "BASE_URL": "https://gateway.example.invalid",
                "API_KEY": "fake-key",
                "OUTPUT_PATH": str(out),
                "RL_UTILS_DIR": str(rl_utils),
                "RL_JOB_RUNTIME_ROOT": str(runtime_root),
                "RL_ZELLIJ_SESSION_NAME": "harbor-rollout-owned",
                "ZELLIJ_SESSION_NAME": "harbor-tui",
                "HARBOR_MONITOR_ENABLED": "0",
                "HARBOR_ONLINE_ANALYSIS": "0",
            }
            first = subprocess.run(
                ["bash", str(START_SCRIPT), "true"],
                check=False, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(first.returncode, 0)
            self.assertTrue(marker.is_dir(), "ownership marker must remain after failed teardown")

            second = subprocess.run(
                ["bash", str(START_SCRIPT), "true"],
                check=False, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(second.returncode, 0, msg=second.stdout + second.stderr)
            self.assertFalse(marker.exists())
            self.assertEqual(
                call_log.read_text(encoding="utf-8").splitlines(),
                [
                    f"delete-session --force hr-{owned_digest}",
                    f"delete-session --force hr-{owned_digest}",
                ],
            )

    def test_failed_enumeration_preserves_ownership_markers(self) -> None:
        owned_digest = "a" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            rl_utils = root / "rl-utils"
            out = root / "out"
            runtime_root = out / "runtime" / "claude-code" / "rl-jobs"
            (root / "home").mkdir()
            marker = runtime_root / f"session-{owned_digest}"
            marker.mkdir(parents=True)

            fake_bin.mkdir(parents=True, exist_ok=True)
            zellij_path = fake_bin / "zellij"
            zellij_path.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'echo "socket unavailable" >&2\n'
                "exit 1\n",
                encoding="utf-8",
            )
            zellij_path.chmod(0o755)
            self._write_noop_rl_server(rl_utils)

            env = {
                "PATH": _minimal_path(fake_bin),
                "HOME": str(root / "home"),
                "AGENT_FLEET_BIN_DIR": str(fake_bin),
                "AGENT_FLEET_PATHS_FILE": str(root / "missing-paths.env"),
                "AGENT_FLEET_RUNTIME_DIR": str(root / "zellij-runtime"),
                "RUN_ID": "rollout-reset-list-fail",
                "ROLLOUT": "1",
                "RESET_RUN": "1",
                "AGENT": "claude-code",
                "MODEL": "fake-model",
                "BASE_URL": "https://gateway.example.invalid",
                "API_KEY": "fake-key",
                "OUTPUT_PATH": str(out),
                "RL_UTILS_DIR": str(rl_utils),
                "RL_JOB_RUNTIME_ROOT": str(runtime_root),
                "RL_ZELLIJ_SESSION_NAME": "harbor-rollout-owned",
                "ZELLIJ_SESSION_NAME": "harbor-tui",
                "HARBOR_MONITOR_ENABLED": "0",
                "HARBOR_ONLINE_ANALYSIS": "0",
            }
            result = subprocess.run(
                ["bash", str(START_SCRIPT), "true"],
                check=False, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(marker.is_dir())

    @staticmethod
    def _calls(sessions: list[str]) -> list[str]:
        return [f"delete-session --force {session}" for session in sessions]
