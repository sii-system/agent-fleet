"""Unit tests for Layer 3 turn-level workspace/session checkpointing and handover."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RL_DIR = Path(__file__).resolve().parents[1]
if str(RL_DIR) not in sys.path:
    sys.path.insert(0, str(RL_DIR))

from rollout_checkpoint import (  # noqa: E402
    AgentSessionStore,
    WorkspaceCheckpointer,
    build_claude_resume_args,
    encoded_json,
    read_json,
    run_layer3_handover,
    sha256_bytes,
)

PINNED_IMAGE = "registry.example.com/tasks/demo@sha256:" + ("b" * 64)
POLICY_DIGEST = "c" * 64


class LocalGuest:
    """In-process sandbox double backed by isolated local temp directories."""

    def __init__(self, guest_id: str, base_dir: Path, image: str = PINNED_IMAGE) -> None:
        self.id = guest_id
        self.image = image
        self.base_dir = base_dir
        self.workspace = base_dir / "workspace"
        self.session = base_dir / "session"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.session.mkdir(parents=True, exist_ok=True)
        self.destroyed = False

    @property
    def roots(self) -> dict[str, str]:
        return {"workspace": str(self.workspace), "session": str(self.session)}

    def run(self, command: str) -> str:
        # Use portable python sha256sum fallback on hosts without GNU sha256sum.
        if command.startswith("sha256sum "):
            target = Path(command.split(" ", 1)[1].strip())
            from rollout_checkpoint import sha256_file

            return f"{sha256_file(target)}  {target}\n"
        result = subprocess.run(
            command,
            shell=True,
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"guest cmd failed ({result.returncode}): {result.stderr}")
        return result.stdout

    def upload(self, local: Path, remote: str) -> None:
        dst = Path(remote)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local, dst)

    def download(self, remote: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(remote, local)


def _seed_workspace(guest: LocalGuest) -> None:
    (guest.workspace / "README.md").write_text("initial\n", encoding="utf-8")
    (guest.workspace / "remove_me.txt").write_text("temporary\n", encoding="utf-8")
    ro_dir = guest.workspace / "ro"
    ro_dir.mkdir()
    (ro_dir / "locked.txt").write_text("v1\n", encoding="utf-8")
    os.chmod(ro_dir, 0o555)


class Layer3CheckpointTest(unittest.TestCase):
    def _prefix_and_turns(self, trial: str, count: int = 2) -> tuple[dict[str, object], list[dict[str, object]]]:
        turns = [
            {
                "job_id": "job-1",
                "trial_id": trial,
                "turn_index": i,
                "policy_checkpoint_digest": POLICY_DIGEST,
                "prompt_ids": [1, 2],
                "token_ids": [3 + i],
                "logprobs": [-0.1],
            }
            for i in range(count)
        ]
        prefix = {
            "job_id": "job-1",
            "trial_id": trial,
            "next_turn": count,
            "prefix_sha256": sha256_bytes(encoded_json(turns)),
            "policy_checkpoint_digest": POLICY_DIGEST,
        }
        return prefix, turns

    def test_capture_and_hydrate_edits_deletions_symlinks_hardlinks_fifos_and_ro_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_root = root / "job"
            g1 = LocalGuest("sbx-old", root / "g1")
            g2 = LocalGuest("sbx-new", root / "g2")
            _seed_workspace(g1)
            _seed_workspace(g2)
            # Both guests share identical logical root paths via a mounted workspace dir.
            # Test with a single mounted path swapped between g1 and g2.
            mount = root / "mount"
            shutil.copytree(g1.base_dir, mount)
            g1_mounted = LocalGuest("sbx-old", mount)
            ck = WorkspaceCheckpointer(job_root, "trial-1", PINNED_IMAGE, g1_mounted.roots)
            ck.baseline(g1_mounted)

            # Mutate workspace: edit file, delete file, add intra-root .. symlink, hardlink, FIFO, ro-dir edit.
            (g1_mounted.workspace / "README.md").write_text("edited\n", encoding="utf-8")
            (g1_mounted.workspace / "remove_me.txt").unlink()
            sub = g1_mounted.workspace / "nested"
            sub.mkdir()
            (sub / "rel_readme").symlink_to("../README.md")
            os.link(g1_mounted.workspace / "README.md", g1_mounted.workspace / "README.hardlink")
            os.mkfifo(g1_mounted.session / "ephemeral.fifo")
            os.chmod(g1_mounted.workspace / "ro", 0o755)
            (g1_mounted.workspace / "ro" / "locked.txt").write_text("v2\n", encoding="utf-8")
            os.chmod(g1_mounted.workspace / "ro", 0o555)
            (g1_mounted.session / "state.json").write_text('{"turn":2}', encoding="utf-8")

            prefix, turns = self._prefix_and_turns("trial-1", 2)
            seal = ck.capture(g1_mounted, prefix, turns, ack=2)

            # Destroy old sandbox and replace mount with a clean fresh baseline sandbox.
            os.chmod(g1_mounted.workspace / "ro", 0o755)
            shutil.rmtree(mount)
            shutil.copytree(g2.base_dir, mount)
            g2_mounted = LocalGuest("sbx-new", mount)
            ticket = ck.hydrate(g2_mounted, seal, prefix, incarnation=1)

            self.assertEqual(ticket["incarnation"], 1)
            self.assertEqual((g2_mounted.workspace / "README.md").read_text(encoding="utf-8"), "edited\n")
            self.assertFalse((g2_mounted.workspace / "remove_me.txt").exists())
            self.assertEqual(os.readlink(g2_mounted.workspace / "nested" / "rel_readme"), "../README.md")
            self.assertTrue((g2_mounted.workspace / "README.md").samefile(g2_mounted.workspace / "README.hardlink"))
            self.assertEqual((g2_mounted.workspace / "ro" / "locked.txt").read_text(encoding="utf-8"), "v2\n")
            self.assertEqual((g2_mounted.session / "state.json").read_text(encoding="utf-8"), '{"turn":2}')
            os.chmod(g2_mounted.workspace / "ro", 0o755)

    def test_escaping_symlink_and_corrupt_blob_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_root = root / "job"
            guest = LocalGuest("sbx-1", root / "g1")
            (guest.workspace / "a.txt").write_text("ok", encoding="utf-8")
            ck = WorkspaceCheckpointer(job_root, "trial-bad", PINNED_IMAGE, guest.roots)
            ck.baseline(guest)

            # Escaping symlink rejected on capture.
            (guest.workspace / "escape").symlink_to("../../etc/passwd")
            prefix, turns = self._prefix_and_turns("trial-bad", 1)
            with self.assertRaises(RuntimeError):
                ck.capture(guest, prefix, turns, ack=1)
            (guest.workspace / "escape").unlink()

            seal = ck.capture(guest, prefix, turns, ack=1)
            manifest = read_json(ck.root / seal / "checkpoint.json")
            blob = ck.blobs / manifest["files"]["tree.json"]
            blob.write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "checksum failed"):
                ck.verify(seal, prefix)

    def test_session_store_and_claude_resume_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = AgentSessionStore(Path(tmp) / "continuity.json")
            store.save(
                trial_id="trial-9",
                policy_checkpoint_digest=POLICY_DIGEST,
                next_turn=3,
                messages=[{"role": "user", "content": "hi"}],
                shell_files={"cwd": b"/workspace/repo\n", "env": b"export RC_MARK=abc\n"},
                cost=0.12,
            )
            restored = store.restore(
                {
                    "trial_id": "trial-9",
                    "policy_checkpoint_digest": POLICY_DIGEST,
                    "next_turn": 3,
                }
            )
            self.assertEqual(restored["shell_bytes"]["cwd"], b"/workspace/repo\n")
            self.assertEqual(restored["counters"]["cost"], 0.12)
            with self.assertRaises(ValueError):
                store.restore(
                    {
                        "trial_id": "trial-9",
                        "policy_checkpoint_digest": POLICY_DIGEST,
                        "next_turn": 4,
                    }
                )
        argv = build_claude_resume_args("12345678-1234-1234-1234-123456789abc", "/workspace")
        self.assertEqual(argv, ["claude", "--resume", "12345678-1234-1234-1234-123456789abc"])
        with self.assertRaises(ValueError):
            build_claude_resume_args("not-a-uuid", "/workspace")

    def test_handover_isolates_failed_spawn_and_supports_resume_from_seals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_root = root / "job"
            trials = ["t-ok", "t-bad"]
            guests: dict[str, LocalGuest] = {}
            cks: dict[str, WorkspaceCheckpointer] = {}
            prefixes: dict[str, dict[str, object]] = {}
            turns_map: dict[str, list[dict[str, object]]] = {}
            incarnations = {"t-ok": 0, "t-bad": 0}
            active_ids: set[str] = set()
            launched: list[str] = []

            for t in trials:
                g = LocalGuest(f"old-{t}", root / f"work-{t}")
                (g.workspace / "f.txt").write_text("base", encoding="utf-8")
                ck = WorkspaceCheckpointer(job_root, t, PINNED_IMAGE, g.roots, baseline_key=t)
                ck.baseline(g)
                (g.workspace / "f.txt").write_text(f"edited-{t}", encoding="utf-8")
                guests[t] = g
                cks[t] = ck
                active_ids.add(g.id)
                prefixes[t], turns_map[t] = self._prefix_and_turns(t, 2)

            class FakeFleet:
                def checkpointer(self, trial: str) -> WorkspaceCheckpointer:
                    return cks[trial]

                def boundary(self, trial: str, _timeout: float) -> int:
                    return 2

                def guest(self, trial: str) -> LocalGuest:
                    return guests[trial]

                def non_resumable(self, _trial: str) -> bool:
                    return False

                def destroy(self, trial: str) -> None:
                    if trial == "t-bad" and guests[trial].id not in active_ids:
                        raise RuntimeError("destroy should not be called when spawn failed")
                    active_ids.discard(guests[trial].id)

                def absent(self, ids: list[str]) -> bool:
                    return not (set(ids) & active_ids)

                def spawn(self, trial: str) -> LocalGuest:
                    if trial == "t-bad":
                        raise RuntimeError("provider spawn failure")
                    # Recreate clean baseline at the same root path.
                    (guests[trial].workspace / "f.txt").write_text("base", encoding="utf-8")
                    fresh = LocalGuest(f"new-{trial}", guests[trial].base_dir)
                    guests[trial] = fresh
                    active_ids.add(fresh.id)
                    return fresh

                def launch(self, trial: str, _ticket: dict[str, object]) -> None:
                    launched.append(trial)

            invalidated: list[dict[str, bool]] = []

            def invalidate(updates: dict[str, bool]) -> None:
                invalidated.append(updates)
                for t in updates:
                    incarnations[t] += 1

            receipt = run_layer3_handover(
                job_root=job_root,
                generation_id="A1",
                trials=trials,
                fleet=FakeFleet(),
                invalidate_agents=invalidate,
                switch_gpus=lambda: {"gpu_generation_id": "A2"},
                get_prefix=lambda t: prefixes[t],
                get_turns=lambda t: turns_map[t],
                get_incarnation=lambda t: incarnations[t],
                workers=4,
            )
            self.assertEqual(launched, ["t-ok"])
            self.assertIn("restart_from_zero", receipt["trials"]["t-bad"])
            self.assertNotIn("seal", receipt["trials"]["t-bad"])
            self.assertEqual(
                (guests["t-ok"].workspace / "f.txt").read_text(encoding="utf-8"),
                "edited-t-ok",
            )
            self.assertEqual(set(receipt["absent"]), {"old-t-ok", "old-t-bad"})
            self.assertEqual(len(invalidated), 2)

            # Verify shared CAS blobs deduplication exists under job_root/blobs.
            self.assertTrue(any((job_root / "blobs").iterdir()))


if __name__ == "__main__":
    unittest.main()
