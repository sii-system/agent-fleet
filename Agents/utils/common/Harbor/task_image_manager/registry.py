"""Skopeo publication, registry inspection, and digest checks."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from .oci import DOCKER_MANIFEST, normalize_oci_image_config
from .oci_layers import RUNFIELD_MAX_OCI_LAYERS, ensure_runfield_layer_limit

SKOPEO_COPY_ATTEMPTS = 3
SKOPEO_COPY_RETRY_DELAY_SECONDS = 3
# Per-invocation skopeo timeout. A single layer upload can legitimately take a
# long time on a busy registry: `copy` is retried up to SKOPEO_COPY_ATTEMPTS
# times, so the default caps one task at roughly 3 x 30 min before it fails and
# releases its concurrency slot. Bulk prebuilds over a shared registry can raise
# this to let slow-but-progressing uploads finish instead of being retried.
SKOPEO_COMMAND_TIMEOUT_SECONDS = float(
    os.environ.get("HARBOR_TASK_IMAGE_SKOPEO_TIMEOUT_SEC", "1800")
)


def log(message: str) -> None:
    print(f"[harbor-task-image] {message}", file=sys.stderr, flush=True)


def safe_tag_component(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip(".-").lower()
    return normalized or "task"


def validate_registry_host(registry: str) -> str:
    host = registry.strip()
    if not host:
        raise ValueError("--registry or YICLOUD_HARBOR_HOST is required")
    if (
        "://" in host
        or "/" in host
        or "@" in host
        or any(character.isspace() for character in host)
    ):
        raise ValueError(
            f"registry must be a bare OCI registry host, got: {registry!r}"
        )
    return host


@dataclass(frozen=True)
class RegistryTarget:
    """The immutable address scope for one task's Harbor repository."""

    registry: str
    project: str
    task_repository: str

    @property
    def repository(self) -> str:
        return f"{self.project}/{self.task_repository}"

    def tag(self, service: str, input_hash: str) -> str:
        return (
            f"{safe_tag_component(service)}-{input_hash.removeprefix('sha256:')[:20]}"
        )

    def tag_ref(self, service: str, input_hash: str) -> str:
        return f"{self.registry}/{self.repository}:{self.tag(service, input_hash)}"

    def digest_ref(self, artifact_digest: str) -> str:
        return f"{self.registry}/{self.repository}@{artifact_digest}"


def check_task_repository(task_identity: str, *, maximum_length: int = 255) -> str:
    """Validate that a task identity can be used verbatim as its repository."""
    if not task_identity:
        raise ValueError("task identity must not be empty")
    if len(task_identity) > maximum_length:
        raise ValueError(
            f"task identity exceeds the {maximum_length}-character repository limit: "
            f"{task_identity!r}; fix the dataset adapter instead of renaming it during upload"
        )
    # OCI/Docker repository path components permit one dot or underscore,
    # two underscores, or one-or-more dashes between lowercase alphanumeric
    # runs. In particular, SWE-Rebench's ``owner__repository-issue`` identity
    # is already valid and must remain unchanged.
    if not re.fullmatch(r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*", task_identity):
        raise ValueError(
            f"task identity is not a valid OCI repository component: {task_identity!r}; "
            "fix the dataset adapter instead of renaming it during upload"
        )
    return task_identity


def is_runfield_registry() -> bool:
    return os.environ.get("HARBOR_TASK_IMAGE_REGISTRY_TYPE", "").strip().lower() == "runfield"


def task_repository(name: str, project: str, *, runfield: bool | None = None) -> str:
    limit = 255 - len(project) - 1
    try:
        return check_task_repository(name, maximum_length=limit)
    except ValueError:
        if runfield is None:
            runfield = is_runfield_registry()
        if not runfield:
            raise
        # Some Hub identifiers (notably SWE-rebench) preserve owner case.
        # Lowercasing alone would merge distinct tasks.
        slug = re.sub("[^a-z0-9]+", "-", name.lower())[:limit - 22].strip("-")
        suffix = hashlib.sha256(name.encode()).hexdigest()[:20]
        return check_task_repository(f"{slug or 'task'}-{suffix}", maximum_length=limit)


def docker_credentials(config_path: Path, registry: str) -> tuple[str, str]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    auths = config.get("auths") or {}
    candidates = (registry, f"https://{registry}", f"http://{registry}")
    entry = next((auths[key] for key in candidates if key in auths), None)
    if not entry or not entry.get("auth"):
        raise RuntimeError(
            f"no inline Docker login found for {registry!r} in {config_path}; "
            "run docker login or configure an explicit supported credential source"
        )
    decoded = base64.b64decode(entry["auth"]).decode("utf-8")
    if ":" not in decoded:
        raise RuntimeError("Docker auth entry has an invalid format")
    username, password = decoded.split(":", 1)
    return username, password


def registry_credentials(config_path: Path, registry: str) -> tuple[str, str]:
    """Prefer the ignored Harbor credential environment, then Docker config."""
    username = os.environ.get("YICLOUD_HARBOR_USERNAME", "").strip()
    password = os.environ.get("YICLOUD_HARBOR_PASSWORD", "")
    if username or password:
        if not username or not password:
            raise RuntimeError(
                "YICLOUD_HARBOR_USERNAME and YICLOUD_HARBOR_PASSWORD must be set together"
            )
        return username, password
    return docker_credentials(config_path, registry)


class SkopeoPublisher:
    """Thin, task-scoped `skopeo` Registry publisher.

    It intentionally delegates blob probing, mounting and upload mechanics to
    skopeo; this class only performs login, copy and independent inspection.
    """

    def __init__(
        self, target: RegistryTarget, username: str, password: str, *, tls_verify: bool
    ) -> None:
        self.target = target
        self.username = username
        self.password = password
        self.tls_verify = tls_verify
        self._logged_in = False
        # `skopeo login` otherwise writes to the process-wide XDG runtime
        # auth.json. Batch prebuild has several independent publisher
        # processes, which can truncate that shared file while logging in.
        self._auth_dir = tempfile.TemporaryDirectory(prefix="opensandbox-skopeo-auth-")
        self._authfile = str(Path(self._auth_dir.name) / "auth.json")

    def close(self) -> None:
        self._auth_dir.cleanup()

    def __del__(self) -> None:
        # Best effort for callers that abort before `prepare_task_images` returns.
        self.close()

    def _environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            environment.pop(name, None)
        return environment

    def _run(self, command: list[str], *, input_text: str | None = None) -> str:
        try:
            completed = subprocess.run(
                command,
                input=input_text,
                text=True,
                stdin=subprocess.DEVNULL if input_text is None else None,
                capture_output=True,
                env=self._environment() if "--src-no-creds" not in command and "--no-creds" not in command else None,
                check=False,
                timeout=SKOPEO_COMMAND_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            # Normalize to RuntimeError: the copy retry loop catches RuntimeError,
            # so a timeout must not escape it as an unhandled SubprocessError.
            raise RuntimeError(
                f"skopeo command timed out after {SKOPEO_COMMAND_TIMEOUT_SECONDS:.0f}s: "
                f"{' '.join(command)}"
            ) from exc
        if completed.returncode:
            error = completed.stderr.strip()[-1000:]
            raise RuntimeError(
                f"skopeo command failed (exit={completed.returncode}): "
                f"{' '.join(command)}; {error or '<no stderr>'}"
            )
        return completed.stdout

    def login(self) -> None:
        if self._logged_in:
            return
        if not self.username and not self.password:
            # Keep anonymous reads independent of ambient Docker credentials.
            Path(self._authfile).write_text('{"auths": {}}\n', encoding="utf-8")
            return
        command = [
            "skopeo",
            "login",
            "--authfile",
            self._authfile,
            self.target.registry,
            "--username",
            self.username,
            "--password-stdin",
        ]
        command.append("--tls-verify=true" if self.tls_verify else "--tls-verify=false")
        self._run(command, input_text=self.password)
        self._logged_in = True

    def _image_url(self, ref: str) -> str:
        return f"docker://{ref}"

    def inspect(self, ref: str) -> dict[str, str] | None:
        self.login()
        # Skopeo 1.4 (the current YiCloud runner package) exposes Digest but
        # not MediaType in inspect templates. Digest is the required cache and
        # runtime identity; the v2s2 copy format determines the media type.
        command = [
            "skopeo",
            "inspect",
            "--authfile",
            self._authfile,
            "--format",
            "{{.Digest}}",
        ]
        command.append("--tls-verify=true" if self.tls_verify else "--tls-verify=false")
        command.append(self._image_url(ref))
        try:
            output = self._run(command).strip().split(maxsplit=1)
        except RuntimeError as exc:
            # Skopeo emits both a 404 and a clear manifest-not-known error for
            # cache misses. Keep real registry/auth errors fatal.
            message = str(exc).lower()
            if (
                ("repository " in message or "artifact " in message)
                and " not found" in message
            ) or any(
                marker in message
                for marker in (
                    "manifest unknown",
                    "repository not found",
                    "name unknown",
                    "status code: 404",
                )
            ):
                return None
            raise
        if not output or not output[0].startswith("sha256:"):
            raise RuntimeError(f"skopeo inspect returned no manifest digest for {ref}")
        return {"artifact_digest": output[0], "media_type": DOCKER_MANIFEST}

    def inspect_config(self, ref: str) -> dict[str, object]:
        """Return the final image config for a published or external image."""
        self.login()
        command = ["skopeo", "inspect", "--authfile", self._authfile, "--config"]
        command.append("--tls-verify=true" if self.tls_verify else "--tls-verify=false")
        command.append(self._image_url(ref))
        try:
            payload = json.loads(self._run(command))
        except ValueError as exc:
            raise RuntimeError(
                f"skopeo inspect --config returned invalid JSON for {ref}"
            ) from exc
        return normalize_oci_image_config(payload)

    def pin_external(self, ref: str) -> tuple[str, str]:
        """Pin the upstream manifest so a changing tag cannot race the copy."""
        digest = self._run([
            "skopeo", "inspect", "--no-tags", "--no-creds", "--format", "{{.Digest}}",
            self._image_url(ref),
        ]).strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"invalid upstream digest for {ref}")
        repository = re.sub(r":[^/]+$", "", ref.partition("@")[0])
        return f"{repository}@{digest}", digest

    def _runfield_source(self, source: str, archive: Path | None, work: Path) -> Path | None:
        """Return a local archive, or None for a direct upstream mirror."""
        if archive is None:
            upstream = self._image_url(source)
            metadata = self._run(["skopeo", "inspect", "--no-tags", "--no-creds", upstream])
            layers = json.loads(metadata)["Layers"] or []
            if 1 <= len(layers) <= RUNFIELD_MAX_OCI_LAYERS and len(set(layers)) == len(layers):
                return None
            archive = work / "upstream.tar"
            self._run([
                "skopeo", "copy", "--src-no-creds", "--dest-compress-format", "gzip",
                upstream, f"oci-archive:{archive}",
            ])
        return ensure_runfield_layer_limit(archive, work / "runfield.tar", log=log)

    def copy(
        self, source: str, destination: str, *, source_is_archive: bool = False
    ) -> dict[str, str]:
        self.login()
        command = [
            "skopeo",
            "copy",
            "--format",
            "v2s2",
            "--dest-authfile",
            self._authfile,
        ]
        command.append(
            "--dest-tls-verify=true" if self.tls_verify else "--dest-tls-verify=false"
        )
        # `--digestfile` captures the manifest digest produced by skopeo's
        # v2s2 conversion. Read it independently from a subsequent inspect so
        # a successful copy cannot silently record a different target tag.
        with tempfile.TemporaryDirectory(prefix="skopeo-copy-") as directory:
            work = Path(directory)
            runfield = is_runfield_registry()
            archive = Path(source) if source_is_archive else None
            if runfield:
                archive = self._runfield_source(source, archive, work)
            if archive is not None:
                source_ref = f"oci-archive:{archive}"
            else:
                source_ref = self._image_url(source)
                if runfield:
                    # Do not forward the destination auth file or insecure HTTP setting.
                    command.append("--src-no-creds")
                else:
                    command.extend(["--src-authfile", self._authfile])
                    command.append("--src-tls-verify=true" if self.tls_verify else "--src-tls-verify=false")
            digest_path = work / "digest"
            copy_command = [
                *command,
                "--digestfile",
                str(digest_path),
                source_ref,
                self._image_url(destination),
            ]
            catalog = RegistryClient(self.target, self) if runfield else None
            tag = destination.rsplit(":", 1)[1]
            before = catalog.runfield_bindings() if catalog else []
            for attempt in range(1, SKOPEO_COPY_ATTEMPTS + 1):
                try:
                    self._run(copy_command)
                    break
                except RuntimeError as exc:
                    if "manifest invalid:" in str(exc).lower():
                        raise
                    # The gateway can drop the manifest PUT after 120 seconds
                    # while the registry continues converting the image.
                    if catalog and re.search(
                        r"\b50[234]\b|timed? ?out|deadline exceeded", str(exc), re.IGNORECASE
                    ) and not re.search(r"reading (source|manifest)|copying blob", str(exc), re.IGNORECASE):
                        return catalog.wait_for_conversion(tag, before)
                    if attempt == SKOPEO_COPY_ATTEMPTS:
                        raise
                    log(
                        "warning: skopeo copy failed "
                        f"(attempt {attempt}/{SKOPEO_COPY_ATTEMPTS}); "
                        f"retrying in {SKOPEO_COPY_RETRY_DELAY_SECONDS}s: {exc}"
                    )
                    time.sleep(SKOPEO_COPY_RETRY_DELAY_SECONDS)
            copied_digest = digest_path.read_text(encoding="utf-8").strip()
        if catalog:
            catalog.wait_for_conversion(tag, before, expected=copied_digest)
        inspected = self.inspect(destination)
        if inspected is None:
            raise RuntimeError(
                f"skopeo copy succeeded but target tag cannot be inspected: {destination}"
            )
        if copied_digest != inspected["artifact_digest"]:
            raise RuntimeError(
                "skopeo copy/inspect digest mismatch for "
                f"{destination}: copy={copied_digest!r} inspect={inspected['artifact_digest']!r}"
            )
        return inspected


class RegistryClient:
    """Task-scoped read client; publishing is intentionally delegated to skopeo."""

    def __init__(
        self,
        target: RegistryTarget,
        publisher: SkopeoPublisher,
        registry_type: str | None = None,
    ) -> None:
        self.target = target
        self.publisher = publisher
        self.registry_type = (
            registry_type
            or os.environ.get("HARBOR_TASK_IMAGE_REGISTRY_TYPE", "harbor")
        ).strip().lower()
        if self.registry_type not in {"harbor", "runfield"}:
            raise ValueError(
                "HARBOR_TASK_IMAGE_REGISTRY_TYPE must be harbor or runfield"
            )
        self._artifacts: list[dict[str, object]] | None = None

    def _catalog_request(self, url: str) -> str | Request:
        if not self.publisher.username or not self.publisher.password:
            return url
        request = Request(url)
        token = base64.b64encode(
            f"{self.publisher.username}:{self.publisher.password}".encode()
        ).decode("ascii")
        request.add_unredirected_header("Authorization", f"Basic {token}")
        return request

    def list_artifacts(self) -> list[dict[str, object]]:
        """List task artifacts using available credentials; only a missing repo is a miss."""
        context = ssl.create_default_context()
        if not self.publisher.tls_verify:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
        if self.registry_type == "runfield":
            return self._list_runfield_artifacts(opener)
        url = (
            f"https://{self.target.registry}/api/v2.0/projects/"
            f"{quote(self.target.project, safe='')}/repositories/"
            f"{quote(self.target.task_repository, safe='')}/artifacts"
        )
        artifacts: list[dict[str, object]] = []
        page = 1
        while True:
            request = self._catalog_request(f"{url}?page_size=100&with_tag=true&page={page}")
            try:
                with opener.open(request, timeout=30) as response:
                    batch = json.load(response)
            except HTTPError as exc:
                if exc.code == 404 and page == 1:
                    return []
                raise
            if not isinstance(batch, list) or any(
                not isinstance(item, dict) for item in batch
            ):
                raise ValueError(
                    "Harbor artifact listing must return a list of objects"
                )
            artifacts.extend(batch)
            if len(batch) < 100:
                return artifacts
            page += 1

    def runfield_bindings(self, opener=None, *, ready_only=False):
        """Fetch exact-repository rows, including pending conversions when polling."""
        if opener is None:
            opener = build_opener(ProxyHandler({}))
        scheme = "https" if self.publisher.tls_verify else "http"
        url = f"{scheme}://{self.target.registry}/api/artifacts"
        artifacts: list[dict[str, object]] = []
        offset = 0
        while True:
            query = urlencode({
                "project": self.target.project,
                "q": self.target.task_repository,
                **({"state": "ready"} if ready_only else {}),
                "kind": "image",
                "offset": offset,
            })
            request = self._catalog_request(f"{url}?{query}")
            with opener.open(request, timeout=30) as response:
                payload = json.load(response)
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                raise TypeError(
                    "Runfield artifact listing must return an items list"
                )
            for item in payload["items"]:
                if not isinstance(item, dict):
                    raise TypeError(
                        "Runfield artifact listing contains an invalid item"
                    )
                if item.get("repository") == self.target.repository and (
                    not ready_only or item.get("state") == "ready"
                ):
                    artifacts.append(item)
            next_offset = payload.get("next_offset") or 0
            if type(next_offset) is not int or next_offset < 0:
                raise ValueError(
                    "Runfield artifact listing returned an invalid next_offset"
                )
            if next_offset == 0:
                return artifacts
            if next_offset <= offset:
                raise ValueError(
                    f"Runfield artifact listing did not advance next_offset: {next_offset}"
                )
            offset = next_offset

    def wait_for_conversion(self, tag, before, *, expected=None, timeout=1800):
        deadline = time.monotonic() + timeout
        while True:
            try:
                rows = self.runfield_bindings()
            except HTTPError as exc:
                if exc.code not in {502, 503, 504}:
                    raise
                rows = []
            except (URLError, TimeoutError):
                rows = []
            for row in rows:
                digest = row.get("digest")
                if expected and digest != expected:
                    continue
                # Runfield attaches tags only to ready bindings. Pending and
                # failed rows may have no tags. Never accept an unchanged old
                # tag after an ambiguous forced push.
                if not expected and row in before:
                    continue
                tags = row.get("tags") or []
                if row.get("state") == "failed" and (not tags or tag in tags):
                    raise RuntimeError(f"Runfield conversion failed for {self.target.repository}:{tag} ({digest})")
                if row.get("state") == "ready" and tag in tags:
                    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                        raise ValueError("Runfield returned an invalid digest")
                    return {"artifact_digest": digest, "media_type": DOCKER_MANIFEST}
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Runfield conversion timed out for {self.target.repository}:{tag}")
            time.sleep(5)

    def _list_runfield_artifacts(self, opener) -> list[dict[str, object]]:
        """Translate Runfield's project catalog into the existing artifact shape."""
        artifacts = []
        for item in self.runfield_bindings(opener, ready_only=True):
            pushed = datetime.fromtimestamp(item["updated"], tz=timezone.utc).isoformat()
            artifacts.append(
                {
                    "digest": item["digest"],
                    "manifest_media_type": DOCKER_MANIFEST,
                    "push_time": pushed,
                    "tags": [{"name": tag, "push_time": pushed} for tag in item.get("tags") or []],
                }
            )
        return artifacts

    def latest_image(
        self,
        service: str,
        *,
        single_service: bool,
        preferred_tag: str | None = None,
    ) -> dict[str, str] | None:
        candidates = []
        # Resolve all services against the same initial repository listing.
        # A build of the first service must not hide an initially empty repo.
        if self._artifacts is None:
            self._artifacts = self.list_artifacts()
        artifacts = self._artifacts
        for artifact in artifacts:
            for tag in artifact.get("tags") or []:
                name = tag["name"]
                if not single_service and not re.fullmatch(
                    rf"{re.escape(safe_tag_component(service))}-[0-9a-f]{{20}}", name
                ):
                    continue
                # Tag time distinguishes tags added to the same artifact.
                push_time = tag.get("push_time") or artifact.get("push_time")
                candidates.append((push_time, name, artifact))
        if not candidates:
            if artifacts:
                raise RuntimeError(
                    f"task repository {self.target.repository!r} has artifacts "
                    f"but no usable tag for service {service!r}"
                )
            return None
        if len(candidates) > 1:

            def order(candidate):
                pushed, name, artifact = candidate
                timestamp = datetime.fromisoformat(pushed.replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                if self.registry_type == "runfield":
                    return name == preferred_tag, timestamp, name, artifact["digest"]
                return timestamp, name == preferred_tag, name, artifact["digest"]

            selected = max(candidates, key=order)
        else:
            selected = candidates[0]
        _, tag, artifact = selected
        digest = artifact["digest"]
        if not isinstance(digest, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", digest
        ):
            raise ValueError("Harbor artifact listing returned an invalid digest")
        return {
            "tag": tag,
            "tag_ref": f"{self.target.registry}/{self.target.repository}:{tag}",
            "artifact_digest": digest,
            "digest_ref": self.target.digest_ref(digest),
            "media_type": artifact.get("manifest_media_type") or DOCKER_MANIFEST,
        }

    def manifest(self, tag: str) -> dict[str, str] | None:
        if self.registry_type == "runfield":
            for artifact in self.list_artifacts():
                if any(entry["name"] == tag for entry in artifact["tags"]):
                    digest = artifact["digest"]
                    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                        raise ValueError("Runfield returned an invalid digest")
                    return {"artifact_digest": digest, "media_type": DOCKER_MANIFEST}
            return None
        return self.publisher.inspect(
            f"{self.target.registry}/{self.target.repository}:{tag}"
        )
