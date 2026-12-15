"""Sync nightly task images. Dry-run reads selection metadata only."""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from runfield_nightly_catalog import DEFAULT_SAMPLE, ROOT, benchmarks, materialize
from runfield_proxy import HTTP_PROXY_KEYS, sanitize_proxy_env
from runfield_registry_project import (
    NIGHTLY_PROJECT,
    ProjectError,
    _origin,
    ensure_project,
    validate_project,
)

sys.path.insert(0, str(ROOT))
from Agents.utils.common.Harbor.task_image_manager.build_engine import (
    base_images,
    proxy_build_args,
)

MANAGER = ROOT / "Agents/utils/common/Harbor/task_image_manager/dataset_cli.py"
MIRROR_ENV = "HARBOR_TASK_IMAGE_DOCKERHUB_MIRROR_PREFIX"


def driver_mirror(env):
    # Older task_cli revisions used this literal before exporting the default.
    default = getattr(base_images, "DEFAULT_DOCKERHUB_MIRROR_PREFIX", "m.daocloud.io/docker.io")
    return base_images.normalize_base_image_registry(env.get(MIRROR_ENV, default))


def manager_environment(builder_env):
    env = builder_env.copy()
    # task_cli defaults an absent prefix to DaoCloud. Its allowlist excludes
    # SWE repositories, so explicitly disable FROM rewriting by default.
    env[MIRROR_ENV] = base_images.normalize_base_image_registry(env.get(MIRROR_ENV, ""))
    # TUNA rejects even direct requests from the nightly runner. The manager
    # already adds configured package hosts to NO_PROXY for Dockerfile RUN.
    env.setdefault("HARBOR_TASK_IMAGE_PIP_INDEX_URL", "https://pypi.org/simple")
    env.setdefault("HARBOR_TASK_IMAGE_CARGO_REGISTRY_URL", "sparse+https://index.crates.io/")
    env.setdefault("HARBOR_TASK_IMAGE_RUSTUP_DIST_SERVER", "https://static.rust-lang.org")
    env.setdefault("HARBOR_TASK_IMAGE_RUSTUP_UPDATE_ROOT", "https://static.rust-lang.org/rustup")
    return env


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", required=True, choices=benchmarks())
    parser.add_argument("--project", default=NIGHTLY_PROJECT)
    parser.add_argument("--random", action="store_true", help="sample randomly (default 10, max 20)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--tasks", default="", help="CSV of short or owner-qualified task names")
    group.add_argument("--sample", type=int, default=DEFAULT_SAMPLE, help="select N tasks (default 10)")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--endpoint", default="http://10.254.73.22:8080")
    parser.add_argument("--allow-insecure-http", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--buildkit-image",
        default=os.getenv("HARBOR_TASK_IMAGE_BUILDKIT_IMAGE"),
        help="override the Buildx driver image (defaults to moby/buildkit via the Hub mirror)",
    )
    parser.add_argument("--export-dir", type=Path, help="retain selected tasks for launch")
    parser.add_argument(
        "--cache-root", type=Path, default=Path.home() / ".cache/agent-fleet/runfield-nightly"
    )
    args = parser.parse_args(argv)
    if not 1 <= args.concurrency <= 16:
        parser.error("concurrency must be 1..16")
    if not 1 <= args.sample <= 20 or len(args.tasks.split(",")) > 20:
        parser.error("nightly selection requires 1 to 20 tasks")
    try:
        validate_project(args.project)
    except ProjectError as error:
        parser.error(str(error))
    if args.export_dir and args.dry_run:
        parser.error("--dry-run only reads metadata and cannot retain tasks")
    return args


def builder_options(env, directory, image, proxies):
    image = image or base_images.mirror_image_ref("moby/buildkit:buildx-stable-1", driver_mirror(env), set())
    options = ["network=host", f"image={image}"]
    for key in ("HTTP_PROXY", "HTTPS_PROXY"):
        if value := proxies.get(key):
            # Driver options persist in Buildx metadata and appear on the command line.
            parsed = urlsplit(value)
            if (
                parsed.username is not None
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                print(f"Skipping potentially sensitive {key} for BuildKit daemon", file=sys.stderr)
                continue
            options.append(f"env.{key}={value}")
    options.append(f"env.NO_PROXY={env['NO_PROXY']}")
    # Buildx parses --driver-opt as CSV, including commas inside NO_PROXY.
    fields = io.StringIO()
    csv.writer(fields, lineterminator="").writerow(options)
    flags = ["--driver-opt", fields.getvalue()]
    # The host daemon needs a mirrored driver, but BuildKit itself can reach
    # Docker Hub. Even with upstream fallback, denied mirrors can fail blob GETs.
    if mirror := base_images.normalize_base_image_registry(env.get(MIRROR_ENV, "")):
        config = directory / "buildkitd.toml"
        config.write_text(f'[registry."docker.io"]\n  mirrors = {json.dumps([mirror])}\n')
        flags.extend(["--buildkitd-config", str(config)])
    return flags


@contextmanager
def builder(env, directory, image, proxies):
    """Isolate the builder because dataset_cli periodically prunes its cache."""
    if not shutil.which("skopeo"):
        raise RuntimeError("skopeo must be on PATH")
    config = directory / "config.json"
    config.write_text('{"auths":{}}\n')
    env["HARBOR_TASK_IMAGE_DOCKER_CONFIG"] = str(config)
    name = "nightly-" + uuid.uuid4().hex[:12]
    subprocess.run(
        [
            "docker",
            "buildx",
            "create",
            "--name",
            name,
            "--driver",
            "docker-container",
            *builder_options(env, directory, image, proxies),
        ],
        check=True,
    )
    try:
        # dataset_cli prunes the selected builder before its first build.
        subprocess.run(["docker", "buildx", "inspect", "--bootstrap", name], check=True)
        env["BUILDX_BUILDER"] = name
        yield
    finally:
        subprocess.run(["docker", "buildx", "rm", name], check=True)


def sync(args, endpoint, output):
    asyncio.run(
        materialize(
            args.benchmark,
            None if args.dry_run else output,
            tasks=args.tasks,
            sample=args.sample,
            randomize=args.random,
            project=args.project,
            batch_size=min(4, args.concurrency),
        )
    )
    if args.dry_run:
        return
    ensure_project(
        args.endpoint,
        args.project,
        os.getenv("RUNFIELD_USER", ""),
        os.getenv("RUNFIELD_PASSWORD", ""),
        allow_insecure_http=args.allow_insecure_http,
    )
    env = dict(
        os.environ,
        HARBOR_TASK_IMAGE_REGISTRY_TYPE="runfield",
        HARBOR_TASK_IMAGE_REQUIRE_PREBUILT="0",
        HARBOR_TASK_IMAGE_DRY_RUN="0",
        YICLOUD_HARBOR_USERNAME=os.environ["RUNFIELD_USER"],
        YICLOUD_HARBOR_PASSWORD=os.environ["RUNFIELD_PASSWORD"],
    )
    env.setdefault("HARBOR_TASK_IMAGE_FRONTEND_CACHE", str(args.cache_root / "frontend"))
    command = [
        sys.executable,
        str(MANAGER),
        str(output / "dataset"),
        args.project,
        "--task-list",
        str(output / "tasks.txt"),
        "--concurrency",
        str(args.concurrency),
        "--registry",
        endpoint.netloc,
        "--project",
        args.project,
        "--registry-tls-verify" if endpoint.scheme == "https" else "--no-registry-tls-verify",
        "--prebuild-root",
        str(args.cache_root / "runs"),
        "--cache-root",
        str(args.cache_root),
    ]
    use_proxy = env.get("HARBOR_TASK_IMAGE_BUILD_USE_PROXY", "1") in {"1", "true", "TRUE"} and any(
        env.get(key) for key in (*HTTP_PROXY_KEYS, "HARBOR_TASK_IMAGE_BUILD_PROXY_URL")
    )
    if not use_proxy:
        command.append("--no-use-proxy")
    if args.force:
        command.append("--force")
    proxies = proxy_build_args(use_proxy, build_network="host")
    with (
        tempfile.TemporaryDirectory() as temp,
        builder(env, Path(temp), args.buildkit_image, proxies),
    ):
        subprocess.run(command, env=manager_environment(env), check=True)


def main(argv=None):
    sanitize_proxy_env()
    args = parse_args(argv)
    endpoint = urlsplit(_origin(args.endpoint, allow_insecure_http=args.allow_insecure_http))
    mirror = driver_mirror(os.environ)
    hosts = [
        *os.getenv("NO_PROXY", "").split(","),
        *os.getenv("no_proxy", "").split(","),
        endpoint.hostname,
        "10.254.73.22",
        "10.254.64.21",
        base_images.base_image_registry_host(mirror),
        base_images.base_image_registry_host(os.getenv("HARBOR_TASK_IMAGE_BASE_IMAGE_REGISTRY", "")),
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudflare.docker.com",
        "production.cloudfront.docker.com",
        "files.pythonhosted.org",
        "static.crates.io",
    ]
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(dict.fromkeys(filter(None, hosts)))
    with tempfile.TemporaryDirectory() as temp:
        sync(args, endpoint, args.export_dir or Path(temp))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
