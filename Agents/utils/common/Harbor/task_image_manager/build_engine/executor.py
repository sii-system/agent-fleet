"""Execute Buildx OCI builds with timeout and process-group cleanup."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

DEFAULT_PLATFORM = "linux/amd64"


def _transient_hub_failure(log_path: Path) -> bool:
    """Match the final BuildKit failure, ignoring earlier recovered progress errors."""
    with log_path.open("rb") as log:
        log.seek(max(0, log_path.stat().st_size - 16384))
        lines = log.read().splitlines()
    return bool(lines and re.search(
        rb'^ERROR: failed to (?:build: failed to )?solve: .*'
        rb'(?:failed to do request: (?:Head|Get) "https://registry-1\.docker\.io/v2/|'
        rb'httpReadSeeker: .*Get "https://production\.(?:cloudfront|cloudflare)\.docker\.com/)'
        rb'[^"]+": '
        rb'.*(?:connection reset by peer|i/o timeout|TLS handshake timeout|'
        rb'context deadline exceeded|DeadlineExceeded)$',
        lines[-1],
    ))


def run_build(
    *,
    environment_dir: Path,
    dockerfile: Path,
    archive_path: Path,
    log_path: Path,
    platform: str,
    timeout_sec: float,
    build_args: dict[str, str],
    target: str | None = None,
    no_cache: bool = False,
    build_network: str = "default",
    secret_files: dict[str, Path] | None = None,
    build_contexts: dict[str, str] | None = None,
) -> None:
    child_env = os.environ.copy()
    child_env.update(build_args)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def execute(command: list[str], log_handle, timeout: float) -> int:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=child_env,
            start_new_session=True,
        )

        def terminate_process_group() -> None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                process.wait()
                return
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()

        try:
            return_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            terminate_process_group()
            raise RuntimeError(
                f"timed out building task image after {timeout:g}s; see {log_path}"
            ) from exc
        except BaseException:
            terminate_process_group()
            raise
        return return_code

    buildx_available = (
        subprocess.run(
            ["docker", "buildx", "version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )
    if not buildx_available:
        raise RuntimeError(
            "docker buildx is required to build benchmark task images, but the "
            "plugin is unavailable or broken; install Docker Buildx and verify "
            "`docker buildx version` before retrying"
        )

    with log_path.open("w", encoding="utf-8") as log_handle:
        command = [
            "docker",
            "buildx",
            "build",
            f"--file={dockerfile}",
            f"--platform={platform}",
            f"--output=type=oci,dest={archive_path},compression=gzip,force-compression=true",
            "--provenance=false",
            "--progress=plain",
        ]
        for name, context in sorted((build_contexts or {}).items()):
            command.extend(("--build-context", f"{name}={context}"))
        for name in sorted(build_args):
            command.extend(("--build-arg", name))
        for secret_id, secret_path in sorted((secret_files or {}).items()):
            command.extend(("--secret", f"id={secret_id},src={secret_path}"))
        if build_network != "default":
            command.append(f"--network={build_network}")
        if no_cache:
            command.append("--no-cache")
        if target:
            command.append(f"--target={target}")
        command.append(str(environment_dir))
        deadline = time.monotonic() + timeout_sec
        code = execute(command, log_handle, timeout_sec)
        # Retry only the build, before publication, with the same inputs and
        # cache. Never include signed Docker Hub URLs in the retry message.
        if code > 0 and _transient_hub_failure(log_path) and deadline - time.monotonic() > 2:
            time.sleep(2)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                print("Retrying build after transient Docker Hub error", file=log_handle, flush=True)
                code = execute(command, log_handle, remaining)
        if code != 0:
            raise RuntimeError(
                f"building task image failed with exit code {code}; see {log_path}"
            )
