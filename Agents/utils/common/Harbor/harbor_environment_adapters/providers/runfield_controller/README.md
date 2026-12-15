# Runfield Controller backend

This package implements Harbor's `BaseEnvironment` for Runfield. One Harbor trial
owns one Sandbox, accessed exclusively through the public `sii-runfield`
(`runfield`) async Python SDK against the Controller `sandbox-lifecycle/v1alpha1`
API through the SDK's bundled or explicitly configured client-host UDS proxy.
Agent Fleet prepares immutable task images. The Controller selects the owning
Node, which manages container lifecycle, image leases and native
filesystem operations. The adapter never accesses Node hosts, Docker sockets,
3FS, EROFS mounts, or lower directories directly.

The stable entrypoint is `runfield_sandbox:RunfieldSandboxEnvironment`.
The shared backend selector resolves it when `HARBOR_ENVIRONMENT_TYPE=runfield`.
Importing the adapter or running `preflight()` does not import `runfield` or
open network sockets; `sii-runfield` is loaded lazily when a Controller
operation runs. All `RunfieldSandboxEnvironment` instances on the same
asyncio event loop share one `runfield.SandboxClient` per endpoint, credentials and transport settings.
For launcher behavior, see [environment adapters](../../README.md).

## Prerequisites and configuration

The Controller must be reachable from the host runner (or via a client-host
`sandbox-client-proxy` daemon). Task images must already be published and
resolvable by the Runfield deployment as canonical OCI manifest digest
references, such as `registry.example/tasks/example@sha256:<64-hex-digest>`;
mutable tags and local Docker builds are rejected. Image precedence is the
`image_ref` environment kwarg, the Bundle Manifest selected by
`bundle_manifest_path` or `HARBOR_OPENSANDBOX_BUNDLE_MANIFEST`, then
`task.environment.docker_image`.

### Request-scoped Agent Toolkits

Obtain a published OCI digest for Pi, Claude Code, or OpenCode from the
Toolkit publisher. The Runfield account needs permission to pull it. Set
`RUNFIELD_TOOLKITS` to an ordered JSON array of up to eight
`registry/repository@sha256:<64-hex-digest>` references. A Harbor trial can
override the default list with `environment.kwargs.toolkits`
(CLI: `--ek 'toolkits=[...]'`).
When changing versions, set the corresponding agent version variable or
`agent.kwargs.version` for that trial. Custom agents without Toolkit
dependencies can omit the setting.

Batch preflight checks the digest syntax, pinned agent version, and native
archive support. At create time, Runfield verifies Registry access and
selects a container Node that supports `toolkit-lowers`. Ordinary tenants
can use `pool-container` without a Node-level `agent_runtimes` entry.

The agent install hooks read `VERSION` and check for executable `bin/node`
and the agent entry point (`bin/pi`, `bin/claude`, or `bin/opencode`) under
`/opt/runfield/toolkits/<agent>/`. Fleet skips per-trial agent cache uploads.

Configure the shared launcher, for example:

```bash
HARBOR_ENVIRONMENT_TYPE=runfield \
RUNFIELD_CONTROLLER_ENDPOINT=https://controller.example \
RUNFIELD_CLIENT_PROXY_SOCKET=/run/runfield/client-proxy.sock \
RUNFIELD_TOOLKITS='["registry.example/tools/claude-code@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]' \
AGENT=claude-code CLAUDE_CODE_VERSION=2.1.90 \
DATASET_NAME=auto DATASET_PATH=/absolute/path/to/tasks \
TOTAL_WORKERS=1 HARBOR_N_CONCURRENT=1 \
  bash Agents/utils/common/Harbor/start.sh
```

Replace the example digest with the reference from the Toolkit publisher.

The endpoint must be an HTTP(S) origin without credentials, path, query or
fragment. Plain HTTP requires explicit `RUNFIELD_CONTROLLER_ALLOW_INSECURE_HTTP=1`.
Set `RUNFIELD_USER` and `RUNFIELD_PASSWORD` together for HTTP Basic authentication
on both batch preflight and the SDK proxy's Controller connection. On runners
with an HTTP proxy, include the Controller host in `NO_PROXY` and `no_proxy`.
The pinned SDK uses UDS for every lifecycle operation.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `RUNFIELD_CONTROLLER_ENDPOINT` | required | Public Controller origin |
| `RUNFIELD_CONTROLLER_ALLOW_INSECURE_HTTP` | `0` | Explicitly allow plaintext HTTP |
| `RUNFIELD_CLIENT_PROXY_SOCKET` | unset | Optional client-host `sandbox-client-proxy` UDS path |
| `RUNFIELD_USER`, `RUNFIELD_PASSWORD` | unset | Controller Basic Auth pair |
| `RUNFIELD_TOOLKITS` | unset | Ordered JSON array of Toolkit digests |
| `RUNFIELD_SANDBOX_TTL_SECONDS` | `7200` | Sandbox lease lifetime |
| `RUNFIELD_SANDBOX_READY_TIMEOUT_SEC` | `300` | Wait for Sandbox readiness |
| `RUNFIELD_SANDBOX_CLOSE_TIMEOUT_SEC` | `120` | Wait for terminal close |
| `RUNFIELD_SANDBOX_REQUEST_TIMEOUT_SEC` | `15` | Control HTTP timeout, at most 60 seconds |
| `RUNFIELD_SANDBOX_EXEC_TIMEOUT_SEC` | `3600` | Default command wait timeout |
| `RUNFIELD_SANDBOX_EXEC_OUTPUT_LIMIT_BYTES` | `2097152` | Requested execution output bound |
| `RUNFIELD_SANDBOX_TRANSFER_MAX_BYTES` | `536870912` | Adapter transfer bound |
| `RUNFIELD_SANDBOX_TRANSFER_TIMEOUT_SEC` | `1800` | Archive HTTP timeout; service deadlines also apply |

Constructor kwargs can override these settings. Services retain their own
protocol, output, capacity and deadline limits; increasing a client setting does
not increase service limits.

## Supported tasks and boundaries

This implementation supports Linux, a single container and root execution.
Docker Compose, Windows, GPUs and TPUs are unsupported. Read-only host bind
inputs are copied into the Sandbox; they are not live host mounts. Writable
mount declarations are accepted only for Harbor's managed `/logs/agent`,
`/logs/artifacts` and `/logs/verifier` outputs.

The adapter uses the SDK container defaults of 2 CPUs and 8 GiB memory.
Harbor logs a warning when a task specifies its own resource limits.
Create and exec preserve the image's OCI working directory unless Harbor
supplies a working directory for the command.

The environment baseline selects `bridge` for public networking and `none`
otherwise. Runfield keeps that network for the lifetime of the Sandbox.
Phase allowlists produce a warning. A public bridge cannot restrict egress
to the listed hosts, and an offline Sandbox cannot reach even a listed
model gateway. Tasks requiring dynamic isolation must not rely on the
advertised compatibility flags.

## Lifecycle and ownership

`start()` validates the definition, submits `create_sandbox` (`wait_until=accepted`)
with a deterministic request ID, records the returned Sandbox ID immediately,
waits for a reachable owning Node via `wait_sandbox_ready`, and then uploads
optional task environment files and read-only inputs. The SDK proxy owns
admission control and the normal blocking wait. On `state_conflict`, the
adapter checks the reported state, refreshes stale handles and retries
transitional states with bounded backoff within the original deadline. Terminal
failures include the sandbox ID and public `last_error` code and message when
available. A state-only conflict gets one bounded status read for diagnostics.
Harbor output
directory creation (`/logs/agent`, `/logs/verifier`, `/logs/artifacts`,
`/artifacts`) is deferred out of `start()` so high-concurrency startup bursts
issue zero empty-directory `PUT /archive` RPCs: the first `exec()` under an
ordinary working directory creates those directories in an isolated outer shell
step (marking them prepared once an execution exits `0`), while a first `exec()`
whose working directory targets `/logs` or `/artifacts` — as well as zero-exec
trials or post-failure downloads — lazily materializes them via
`_prepare_harbor_directories()` before use.
Image delivery is `lazy-required` with `fallback: none`; `force_build` is not
forwarded. A failed startup with a known Sandbox ID attempts a shielded close
before propagating the error.

`stop()` calls `close_sandbox(..., wait=True)` and waits for `closed` or
`create_failed`, evicting the active SDK handle once terminal close succeeds.
Retaining a stopped Sandbox is unsupported: `delete=False` emits a warning and
still closes it. Image cache reclamation belongs to the deployment, not this
adapter.

## Command execution

Harbor commands run under root without a login shell:

- Commands up to `4096` UTF-8 bytes without NUL bytes run directly as
  `["/bin/bash", "-c", command]`.
- Commands in `4097..98304` UTF-8 bytes (`4 KiB..96 KiB`, safely below Linux
  `MAX_ARG_STRLEN`) without NUL bytes split on valid UTF-8 codepoint boundaries
  into `<= 4096`-byte positional chunks and run inline via an unexported random
  `__rf_cmd_<hex>` positional-shift bootstrap (`while [ "$#" -gt 0 ]; do ...; shift; done; export -n ...; exec /bin/bash -c "$..."`)
  with zero host temporary files, zero caller environment mutation and zero
  `PUT /archive` RPCs.
- Commands exceeding `98304` UTF-8 bytes (or containing NUL bytes) fall back to
  uploading a private script under `/tmp` via `upload_file` and executing
  `["/bin/bash", remote_path]`.

Execution uses two-phase submission (`create_execution` followed by
`wait_execution`, skipping the wait RPC when an accepted record is already
terminal with zero committed bytes and no truncation). It does not provide
realtime streaming. The output callback receives completed output. Truncated
streams and `recovery_required` are reported as errors.

A `dependency_unavailable` wait failure reattaches to the same execution
with exponential backoff under the original deadline. The `request_attempts`
constructor option bounds total wait attempts (default 3, maximum 5).
The adapter never resubmits the command.

On wait timeout or caller cancellation, `_abort_execution_on_wait_exit` first
attempts single-execution `cancel_execution`. When the execution transitions to
`canceled` (or `state_conflict` confirms natural terminal completion via
`execution_status`), the Sandbox remains alive. Closing the Sandbox is used only
as a fallback when `close_on_timeout=True` and single-execution cancellation
cannot guarantee termination. Best-effort probes pass `close_on_timeout=False`
so a probe timeout never destroys the shared Sandbox.

## Native filesystem transfers and path probes

File transfer, directory preparation and clean path probes (`is_dir` / `is_file`
via `GET /v1alpha1/sandboxes/{id}/archive/stat`) do not depend on Python, tar,
chmod, mkdir, pwd or cleanup commands inside the task image.

- `PUT /v1alpha1/sandboxes/{id}/archive?path=/` streams an uncompressed tar with
  a known `Content-Length` (`1..512 MiB`) and `Content-Type: application/x-tar`.
- `GET /v1alpha1/sandboxes/{id}/archive?path=/absolute/container/path` streams an
  uncompressed tar to host staging.
- Paths are normalized absolute container paths. The single value `.` refers
  to the OCI working directory, resolved by Node from runtime metadata.

Uploads have Docker archive-copy semantics: an error can leave partial writes,
and uploads are never transparently retried. Downloads are bounded, validated
and staged on the host before committing local output. Directory downloads
skip absolute symlinks and warn with the count so other files remain available.
The adapter never follows these links. Unsafe member paths, escaping relative
links and absolute hardlinks still fail validation.

For `download_dir("/", ...)` only, Moby's `/` and `/path` archive names and
root-relative hardlink targets are rebased into local staging. Other downloads
still reject absolute member names. Root exports reject absolute symlink
targets. All transfers reject traversal.

## Source layout and validation

| Module | Responsibility |
| --- | --- |
| `adapter.py` | Harbor interface, configuration, task/resource/network boundaries |
| `runtime_preflight.py` | Batch-wide Node archive and exact Toolkit capability checks |
| `lifecycle.py` | Stable create identity, two-phase readiness, startup compensation and close |
| `execution.py` | Two-phase execution wait, UTF-8 chunked argv, single-command cancel and stat probes |
| `transfer.py` | Host archive packing/extraction and lazy Harbor output directory preparation |
| `archive_client.py` | Bounded archive upload/download and container-external stat delegation |
| `client.py` | Lazy `sii-runfield` loader, loop-scoped shared `SandboxClient`, handle map and error translation |

Run the focused regression suites from the repository root with the prepared
Harbor runner and pinned Ruff version:

```bash
PYTHONPATH=. python -m unittest discover \
  -s Agents/utils/common/Harbor/tests -p 'test_runfield*.py' -v
ruff check --config .github/ruff.toml \
  Agents/utils/common/Harbor/harbor_environment_adapters/providers/runfield_controller \
  Agents/utils/common/Harbor/tests/test_runfield*.py
```

Unit tests cover lazy SDK loading, shared per-loop `SandboxClient` pooling,
lifecycle, UTF-8 chunked command delivery, single-command cancellation, host
file semantics, transport failures and capability preflight in standalone CI
mode without requiring `sii-runfield` at import time.
