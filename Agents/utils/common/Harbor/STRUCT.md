# Harbor Common Structure

This directory contains shared Harbor orchestration code. It does not own task lists or agent-specific integration code.
RL rollout implementation lives in `Agents/utils/rl`; this directory only
keeps the shared entry point and Harbor runner wrappers.

## Backend selection

`harbor_environment_adapters/core/config.py` owns BackendPlan selection.
`backend_plan.py` projects the plan into legacy environment variables for fixed,
registry, rollout, and preflight consumers. Python startup hooks read the same
serialized plan. See [adapter handoff](harbor_environment_adapters/README.md).

`core/launch.py` derives the existing launch capabilities, qz source defaults,
backend validation, and environment arguments from that plan. `backend_launch.py`
is the SDK-free Shell handoff. `task_image_manager/launch.py` selects explicit
images, v1/v2 Bundle manifests, or task.toml images before generating the existing
single-task image CLI arguments. These helpers make no remote calls.

`harbor_environment_adapters/providers/opensandbox_yicloud/` owns the YiCloud
runtime, split into adapter, configuration, client, lifecycle, services,
execution, transfer, async commands, packing, S3 staging, and S3 profile
resolution. `yicloud_opensandbox.py` is its only Harbor-root compatibility
module; internal callers use package paths and the S3 prewarm path uses the
package CLI. `providers/e2b_series/qz_legacy/adapter.py` preserves the qz
implementation. `qz_e2b_sandbox.py` retains its Harbor import path as a
compatibility module.

## Files

```text
Agents/utils/common/Harbor/
├── start.sh                    # Main zellij launcher
├── env.sh                      # Path resolution and runtime defaults
├── env/                        # Ordered configuration and shared shell helpers
├── env.py                      # JSON and data/cache helpers invoked by env.sh
├── gen_harbor_zellij_layout.sh # zellij layout generator
├── monitor_harbor.sh           # Monitor pane orchestration
├── harbor_monitor_utils.py     # Monitor summary calculations
├── run_harbor_worker.sh        # Worker loop for one zellij pane
├── run_harbor_registry.sh      # Registry runner with optional final-pane hold
├── harboropik.sh               # Harbor CLI orchestration with Opik setup
├── backend_plan.py             # Shared backend selection and launch capability projection
├── backend_launch.py           # SDK-free validation, image selection, and environment args
├── docker_runtime.py           # Docker verifier PATH and SWE Atlas keepalive compatibility
├── apt_sources.py              # Runtime APT mirror bootstrap and source-file updates
├── harbor_shell_utils.py       # Event, JSON, URL, and mount helpers
├── qz_repository_environment_plan.py # Repository/revision final-image plan producer
├── qz_task_instruction.py      # Exact QZ setup-prefix handoff before agent run
├── run_kubevirt_windows.sh     # Windows-only Harbor launcher; skips Linux installers
├── kubevirt_windows/           # KubeVirt/CDI lifecycle, WAA/ALE Windows transports, environment and agent bridge
├── docker_windows/             # Local Dockur Windows lifecycle and isolated storage per trial
├── windows_guest.py            # Shared Windows command/file operations and log recovery
├── KUBEVIRT_WINDOWS_README.md  # Windows image, guest transport, and consumer contracts
├── prepare_local_deps.sh       # Thin Python launcher
├── prepare_local_deps.py       # Package/cache preparation implementation
├── python_runtime.py           # Shared portable Python runtime builder
├── verifier_runtime/
│   ├── README.md               # Portable verifier runtime contract
│   ├── python_runtime.py       # Reusable static verifier-runtime primitive
│   └── swe_rebench_v2_bundle_preparer/
│       ├── README.md           # Bundle and self-check contract
│       ├── __init__.py         # Bundle builder and validator
│       ├── __main__.py         # Direct package-directory entrypoint
│       ├── self_check.py       # Python verifier runtime self-check
│       └── self_check.sh       # Fixed executable self-check dispatcher
├── runner-requirements.txt     # Exact direct dependencies for the runner image
├── setup_runner_env.sh         # Explicit host setup / image validation
├── harbor_prepare_runner_cli.py # Startup validation for the configured CLI
├── harbor_worker_utils.py
├── model-fusion/
│   └── router_cli_utils.py     # Shared Router build/config/launcher helpers
├── compose_bundle.py            # Dockerfile/Compose to provider-neutral BundleSpec
├── task_image_manager/           # Image build, publish, cache, and Bundle manifest
│   ├── task_cli.py              # Single-task arguments, output, and exit codes
│   ├── launch.py                # Launch-time image inputs and task CLI argument planning
│   ├── dataset_cli.py           # Dataset scheduling, failure handling, GC, and summary
│   ├── prebuild_dataset.sh      # Config/Python selection and dataset CLI exec
│   ├── README.md                # Image preparation contract
│   ├── build_engine/            # Build execution and Dockerfile rendering
│   │   ├── image_build.py       # Complete image build and temporary artifact lifetime
│   │   ├── executor.py          # Buildx OCI archive execution, timeout, and cleanup
│   │   ├── base_images.py       # External FROM resolution and immutable contexts
│   │   ├── arguments.py         # Build args and proxy settings
│   │   ├── dockerfile_renderer/ # Dockerfile renderer and its concrete strategies
│   │   │   └── strategies/      # APT, curl/wget, package, and Git strategies
│   │   └── frontend/            # Pinned BuildKit frontend and RUN lowering hook
│   ├── registry.py              # Skopeo copy/inspect and digest checks
│   ├── image_build_state.py         # Local image records, build locks, and log paths
│   ├── source_urls.py           # Shared build-source URL validation
│   ├── build_sources.py         # Shared pre-build source selection policy
│   ├── dependency_gateway.py    # Gateway source mapping and health probing
│   ├── task_preparation.py      # Single-task preparation orchestration
│   ├── service_images.py        # One service image: reuse, build, publish
│   ├── task_image_identity.py   # Original task environment hashing
│   ├── uploaded_bundle_cache.py # Uploaded Bundle validation and persistence
│   ├── oci.py                   # OCI archive and image metadata operations
│   └── task_bundle/             # Task image Bundle abstraction; no I/O
│       ├── __init__.py          # Bundle types and assembly exports
│       └── manifest.py          # Manifest data and runtime configuration derivation
├── OPENSANDBOX_IMAGE_MANAGER.md # Index: image preparation, Compose input, and runtime handoff
└── scripts/
    ├── monitor.py              # Monitor CLI entrypoint and path resolution
    ├── controller.py           # Submit benchmark decisions and user-controlled Fixer actions
    ├── analyzer_subagent.py    # Analyzer entrypoint for Pi/GLM-5.2 root-cause analysis
    ├── harbor_analyzer/        # Analyzer policy, Pi adapter, contracts, and output validation
    ├── harbor_pi_runtime/
    │   ├── config.py           # Shared Pi connection and provider configuration
    │   └── process.py          # Isolated Pi process and JSON-event helper
    ├── harbor_runtime/
    │   ├── artifacts.py        # Shared serialization and atomic artifact writes
    │   ├── identity.py         # Cross-stage task identity
    │   └── process_identity.py # Stable process ownership identity
    ├── harbor_monitor/
    │   ├── artifacts.py        # Queue, result, manifest, environment, and state I/O
    │   ├── classification.py   # Task and benchmark status classification
    │   ├── evaluator.py        # Compose one control-free monitor observation
    │   ├── contracts.py        # User, analyzer, and runner output contracts
    │   └── runner.py           # Observation and follow-loop orchestration
    ├── harbor_controller/
    │   ├── policy.py           # Select wait/notify and state-safe user choices
    │   ├── decision.py         # Validate, deduplicate, and defer user decisions
    │   ├── executor.py         # Validate and execute user-approved run-local controls
    │   ├── fixer.py            # Start, approve, cancel, and inspect run-local Fixer workflows
    │   └── analyzer_dispatch.py # Deduplicate and spool Analyzer handovers
    ├── fixer.py                # Fix Plan Generation CLI
    ├── harbor_fixer/
    │   ├── agent_invocation.py # Fixer prompt assembly and Pi adapter
    │   ├── analyzer_inputs.py  # Analyzer artifact to task-input translation
    │   ├── artifact_io.py      # JSON, JSONL, and text artifact I/O
    │   ├── executor.py         # Ordered Fix Plan command execution
    │   ├── plan_generation.py  # Task summary and plan generation flow
    │   ├── planning_context/   # Runtime inventory and workspace evidence
    │   ├── policy/             # T1 rules, path routing, and T2/T3 Agent policy
    │   ├── prompts.py          # Task and plan agent contracts
    │   ├── report/             # Summary runtime, JSON generation, and Markdown rendering
    │   ├── validation.py       # Plan, execution, and verification validation
    │   ├── verification/       # Selection, rerun, and Harbor-state details
    │   └── verifier.py         # Verification public entry points
    ├── online_rule_analyzer.py # Optional console-only online analysis
    └── write_harbor_registry_summary.py # Native registry summary writer
```

Analyzer architecture and output boundaries are documented in
[ANALYZER_ARCHITECTURE.md](ANALYZER_ARCHITECTURE.md). Analyzer credentials stay
in the environment as `HARBOR_ANALYZER_*` variables.

`harbor_pi_runtime` owns only provider setup, isolated process lifecycle,
JSON-event validation, final JSON extraction, and provenance shared by Harbor
Pi callers. Analyzer-specific tool access, path gating, prompts, artifact
locations, and error compatibility remain in `harbor_analyzer/pi.py`.

## Environment Modules

`env.sh` is the user-facing source entry point for launchers, workers, and
rollout. It exposes only quick-start settings and delegates initialization to
`env/bootstrap.sh`. The bootstrap resolves paths and loads saved configuration
first; after the user defaults are applied, `env/runtime.sh` loads the modules,
initializes queue paths, exports runtime settings, and loads helpers. Both are
sourced at top level so custom rollout configuration retains shell scope.
`SCRIPT_DIR` always refers to the Harbor directory, not `env/`.

The quick-start block owns `AGENT`, `MODEL`, `BASE_URL`, `API_KEY`,
`DATASET_NAME`, `DATASET_PATH`, and `TOTAL_WORKERS`, plus the optional
`MIN_TEST` and `OPIK_URL` switches. Derived settings and advanced defaults stay
in the modules below. Runtime and saved configuration keep their existing
precedence; credentials belong in `config.local.env` or the shell environment.

| Module under `env/` | Responsibility |
| --- | --- |
| `bootstrap.sh` | Paths, saved configuration, and prerequisite setup |
| `runtime.sh` | Ordered module loading, queue paths, and runtime exports |
| `defaults.sh` | Run paths, gateway/diagnostic/tracing defaults, and runner/cache locations |
| `agent_config.sh` | Model routing, generation settings, OpenCode configuration, and agent validation |
| `sandbox_config.sh` | Provider connections, upload settings, and preflight defaults |
| `rollout_config.sh` | Load `RL_ENV_FILE` and derive shared rollout defaults |
| `environment_config.sh` | Delegate backend selection/policy to Python; select verifier bundle and image settings |
| `lifecycle.sh` | Run directories, process identity, shutdown, and reset |
| `datasets.sh` | Dataset resolution, task filtering, and queue claims |
| `dependencies.sh` | Cache preparation/delivery, verifier bundles, and worker readiness |

Configuration module order is intentional: model/gateway defaults precede
generated agent configuration, and rollout configuration precedes effective
backend selection. Helper modules only define functions. Keep their public
function names and the explicit export list in `env/runtime.sh` stable; structured
parsing and data workflows continue to live in the existing Python helpers.

## Shell and Python Boundaries

Shell entry points own environment composition and top-level process
lifecycle. Their Python helpers own delegated parsing and data workflows,
including external commands required to complete them:

| Shell caller | Python helper | Delegated responsibility |
| --- | --- | --- |
| `prepare_local_deps.sh` | `prepare_local_deps.py` | Downloads, runtime archives, npm caches, and manifest generation |
| `prepare_local_deps.py` and `env.sh` | `python_runtime.py` | Builds and validates the reusable Agent-side Python runtime primitive |
| `env.sh` | `verifier_runtime/python_runtime.py` | Builds and validates the reusable static verifier-runtime primitive |
| `env.sh` | `verifier_runtime/swe_rebench_v2_bundle_preparer/` | Composes and validates the SWE-rebench-V2 verifier bundle |
| `harboropik.sh` and model-fusion wrappers | `harbor_shell_utils.py` | Structured events, JSON normalization, URL parsing, and read-only mount JSON |
| `env/environment_config.sh` | `backend_plan.py`, `harbor_environment_adapters/core/launch.py` | Project the shared plan, launch capabilities, and qz source defaults |
| `harboropik.sh` and verifier transport selector | `backend_launch.py` | Backend/agent validation, transport policy, and Harbor environment arguments |
| `harboropik.sh` | `task_image_manager/launch.py` via `backend_launch.py` | Image precedence, v1/v2 manifest parsing, task image lookup, and image CLI arguments/result validation |
| `harboropik.sh` | `harbor_shell_utils.py check-http` | Docker Hub and Opik preflight response classification, exit status, and online event severity |
| `monitor_harbor.sh` | `harbor_monitor_utils.py` | Reward, success, exception, and environment statistics |
| `Agents/utils/rl/run_rl_rollout_server.sh`, `run_rl_rollout_worker.sh`, `monitor_rl_rollout.sh` | `Agents/utils/rl/rollout_worker_utils.py` | Request headers/JSON, LLM kwargs, result assembly, and monitor rendering |
| Mimo/OpenRouter `run_tb21.sh` | `model-fusion/router_cli_utils.py` | Wheel metadata/extraction, doctor validation, and task-list conversion |

The Python command surfaces are internal implementation boundaries; operators
continue to use the shell entry points documented in the README files.

Backend helpers run with `python3 -S`, keeping provider startup hooks inactive
while inspecting local launch inputs. Shell evaluates only their fixed variable
names and quoted array elements after a successful exit; failures emit no partial
assignments. Shell still owns Docker/curl processes, image CLI execution, runtime
directories, agent argument collection, and Harbor process/exit handling. The
image CLI uses the configured runner Python as before.

## Verifier Isolation

TODO: Execute verification in a Sandbox isolated from the agent's Sandbox.
The current shared-Sandbox model allows an agent to tamper with verifier
dependencies or runtime state and therefore cannot provide a security boundary
against intentional grading manipulation.

## Path Resolution

`env.sh` computes paths relative to this file:

- `REPO_ROOT`: repository root
- `AGENTS_DIR`: `REPO_ROOT/Agents`
- `TASKS_DIR`: `REPO_ROOT/Tasks`
- `HARBOR_CLAUDE_CODE_DIR`: Claude Code integration directory
- `HARBOR_OPENCODE_DIR`: OpenCode integration directory
- `HARBOR_PI_DIR`: Pi integration directory

## Task Resolution

`DATASET_NAME` selects a built-in local dataset alias:

- `seta`: `Tasks/SETA/harbor_tasks.txt`
- `sweverify`: `Tasks/SWE-verify/harbor_tasks.txt`
- `smith`: `Tasks/SWE-smith/harbor_tasks.txt`
- `terminalbench21`: `Tasks/Terminal-bench-2/harbor_terminalbench21_tasks.txt`

`TASK_SOURCE_FILE` overrides the built-in selection. If `DATASET_NAME` contains
`/` or `@`, it is treated as a Harbor registry dataset id and passed directly to
`opik harbor run --dataset`. Registry datasets can use the normal zellij
entrypoint as a single-pane wrapper around `harboropik.sh`; the local
multi-worker queue mode still expects a materialized `TASK_FILE`.

`agent-fleet-swe-rebench-v2` is the canonical local alias for output from the
official adapter under `Tasks/SWE-rebench-v2`. It intentionally has no built-in
task list and requires an explicit `DATASET_PATH`. The alias also selects the
portable verifier runtime bundle on every supported backend. The runner stores
that trusted bundle under `AGENT_FLEET_CACHE_DIR/verifier-runtimes`, separately
from `LOCAL_WHEEL_DIR`, so verifier preparation does not change the selected
Agent dependency source.

Typical dataset paths:

| Dataset | `DATASET_NAME` | `DATASET_PATH` | Metric | Suggested workers |
| --- | --- | --- | --- | --- |
| SETA | `seta` | `/workspace/seta-env/Harbor-Dataset` | success rate | `80` |
| SWE-Smith | `smith` | `/workspace/harbor/datasets/swesmith` | reward | `80` |
| Terminal-Bench 2.1 | `terminalbench21` | `/workspace/terminal-bench-2-1/tasks` | success rate | `20` |
| SWE-bench Verified | `sweverify` | `/workspace/swebench-verified` | success rate | `20` |
| Official SWE-rebench-V2 | `agent-fleet-swe-rebench-v2` | materialized adapter output | reward | start with `1` |
| Harbor registry dataset | `owner/name` or `owner/name@version` | unset | set `METRIC_MODE` if needed | runner concurrency |

## Main Variables

| Variable | Purpose |
| --- | --- |
| `AGENT` | `claude-code`, `opencode`, `pi`, or `dsh-sdk-minimal` |
| `MODEL` | Model name passed to Harbor |
| `BASE_URL` | Model gateway base URL |
| `API_KEY` | Model gateway API key |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | Fixed-benchmark host defaults from `API_KEY` for task/verifier placeholders; explicit values, including empty values, win |
| `OPENAI_BASE_URL` / `OPENAI_API_BASE` | Fixed-benchmark host defaults from the normalized `BASE_URL` plus `/v1`; explicit values, including empty values, win independently |
| `ANTHROPIC_BASE_URL` | Fixed-benchmark host default from the normalized, versionless `BASE_URL`; explicit values, including empty values, win |
| `HARBOR_TEMPERATURE` | OpenCode or DSH sampling temperature for fixed benchmark runs; unset globally and defaults to `1.0` for DSH |
| `HARBOR_TOP_P` | OpenCode or DSH nucleus-sampling value for fixed benchmark runs; unset globally and defaults to `0.95` for DSH |
| `HARBOR_MAX_TOKENS` | Maximum output tokens for OpenCode, Claude Code, or Pi fixed benchmark runs; defaults to existing agent limits when unset |
| `DATASET_NAME` | Built-in selector, canonical local alias, or Harbor registry dataset id |
| `DATASET_PATH` | Local dataset directory |
| `TASK_SOURCE_FILE` | Explicit task list path |
| `FLEET_TASKS` | Internal normalized exact task selection from `run_fleet.sh`; unsupported with `ROLLOUT=1` |
| `TOTAL_WORKERS` | Number of zellij workers |
| `HARBOR_N_CONCURRENT` | Harbor concurrency, normally the same as `TOTAL_WORKERS` |
| `HARBOR_N_ATTEMPTS` | Attempts per task across direct and queue-worker runs; defaults to `1` |
| `HARBOR_MAX_RETRIES` | Retries per failed attempt; defaults to `2` |
| `HARBOR_INCLUDE_TASKS` | Comma-separated task filter |
| `RUN_ID` | Run name |
| `OUTPUT_ROOT` | Parent directory for runs; defaults to `<repo>/runs` |
| `OUTPUT_PATH` | Full output directory |
| `HARBOR_ZELLIJ_SESSION_NAME` | Safe default session name derived from the effective agent, dataset, model, and timestamp |
| `HARBOR_ZELLIJ_CLOSE_ON_COMPLETE` | `1` closes fixed benchmark sessions after summary generation; `0` keeps the final pane open |
| `HARBOR_ZELLIJ_KEEP_ON_FAILURE` | Defaults to `1` for interactive or detached launches and `0` for noninteractive foreground runs |
| `OPIK_URL` | Opik API URL, usually ending in `/api` |
| `OPIK_API_KEY` | Opik API key |
| `OPIK_PROJECT_NAME` | Opik project name; defaults to the effective agent, dataset, model, and timestamp |
| `TRACE_PLUGIN_SOURCE_DIR` | Tracing source path, defaults to `third_party/agent-opik-plugin` |
| `OPIK_URL` | Opik API endpoint; set enables trace upload, empty disables it |
| `CLAUDE_CODE_VERSION` | Claude Code package version used by local dependency cache |
| `OPENCODE_VERSION` | OpenCode package version used by local dependency cache |
| `PI_VERSION` | Pi fork package version used by the local dependency cache; defaults to `0.81.1` |
| `LOCAL_WHEEL_DIR` | Local dependency cache directory |
| `LOCAL_WHEEL_PORT` | Preferred local dependency HTTP server port |
| `LOCAL_WHEEL_PORT_ATTEMPTS` | Number of local port attempts |
| `HARBOR_REMOTE_WHEEL_SERVER_URLS` | Comma-separated fallback dependency cache URLs |
| `HARBOR_CC_WEB_MCP_ENABLED` | Set to `1` to build, cache and enable the bundled Exa MCP; `0` disables it |
| `HARBOR_SKIP_DOCKERHUB_PREFLIGHT` | Skip Docker Hub preflight connectivity check |

`HARBOR_N_ATTEMPTS` replaces both `HARBOR_RUNS` and `N_ATTEMPTS`.
The old names remain input aliases: the canonical value wins, then
`HARBOR_RUNS`, then `N_ATTEMPTS`. Empty attempt/retry values use the next
fallback or default, matching the previous numeric settings. `MAX_RETRIES`
and `INCLUDE_TASKS` are
input aliases for `HARBOR_MAX_RETRIES` and `HARBOR_INCLUDE_TASKS`. An explicitly
empty canonical task filter suppresses a stale legacy filter. Internal
launchers use only the canonical names; update custom scripts that read the
old exported defaults. Rollout and Fixer verification force one attempt.

`OPIK_URL` is the sole Harbor tracing endpoint setting. `OPIK_URL_OVERRIDE`
and `OPIK_BASE` are derived for tracing-hook compatibility and dashboard
links; supplied values no longer select separate endpoints. Move any endpoint
configuration to `OPIK_URL`. An empty `OPIK_URL` still disables tracing.

| Variable | Meaning |
| --- | --- |
| `HARBOR_FORCE_BUILD` | Build task images locally instead of using prebuilt images |
| `HARBOR_TASK_IMAGE_REQUIRE_PREBUILT` | Resolve a prebuilt task image and fail on a cache miss without invoking Docker |
| `HARBOR_TASK_IMAGE_REGISTRY_TYPE` | Artifact catalog API: `harbor` (default) or `runfield` |
| `HARBOR_TIMEOUT_MULTIPLIER` | General Harbor timeout multiplier |
| `HARBOR_AGENT_TIMEOUT_MULTIPLIER` | Agent execution timeout override |
| `HARBOR_AGENT_SETUP_TIMEOUT_MULTIPLIER` | Agent setup timeout multiplier |
| `HARBOR_OPENSANDBOX_IMAGE_REF` | Legacy explicit single-image override; it must be fully qualified under `YICLOUD_HARBOR_HOST` |
| `HARBOR_OPENSANDBOX_BUNDLE_MANIFEST` | Optional versioned service Bundle Manifest; every service image must be fully qualified under `YICLOUD_HARBOR_HOST` |
| `HARBOR_TASK_IMAGE_BENCHMARK` | Benchmark identifier recorded in generated OpenSandbox Bundles and used for image/cache identity |
| `HARBOR_VERIFIER_BENCHMARK` | Dataset identity used only to select a verifier runtime bundle; rollout workers set it per request without replacing the Harbor task image/cache identity |
| `HARBOR_TASK_IMAGE_CACHE_ROOT` | H-local Registry records, image locks, build logs, and immutable Bundle cache root |
| `HARBOR_TASK_IMAGE_PREBUILD_USE_LOCAL_UPLOAD_CACHE` | Dataset prebuild local uploaded-Bundle index switch; defaults to `1` and avoids Registry lookup after a content-hash match |
| `HARBOR_TASK_IMAGE_PREBUILD_SKIP_HASH_VERIFICATION` | Trust a matching target/task entry in the local uploaded-Bundle index without parsing or hashing task content; defaults to `0` |
| `HARBOR_TASK_IMAGE_DOWNLOAD_SOURCE_URL` | Optional prebuild-only cache root used by temporary BuildKit RUN-time wrappers for cacheable `curl`/`wget` HTTP(S) GETs; unseen URLs fill on demand, while requests whose behavior cannot be preserved bypass the cache |
| `HARBOR_TASK_IMAGE_PUB_HOSTED_URL` | Optional provider-neutral Dart Pub source injected only while task images build; empty preserves the Dart default |
| `HARBOR_TASK_IMAGE_JULIA_PKG_SERVER` | Optional provider-neutral Julia package server injected only while task images build; empty preserves the Julia default |
| `YICLOUD_HARBOR_HOST` | Required Harbor registry host used for publication and every OpenSandbox image pull; set the real value in `config.local.env` or the environment |
| `YICLOUD_HARBOR_PROJECT` | Externally provisioned Harbor Project for the selected benchmark; task repositories are derived per task |
| `YICLOUD_HARBOR_TLS_VERIFY` | Whether `skopeo` verifies the configured Harbor TLS certificate; current internal ingress requires `0` |
| `YICLOUD_SANDBOX_CPU` | OpenSandbox request CPU flavor, default `2` to match the current prewarm pool |
| `YICLOUD_SANDBOX_MEMORY` | OpenSandbox request memory flavor, default `8Gi` to match the current prewarm pool |
| `YICLOUD_SANDBOX_LIFECYCLE_MINUTES` | Maximum OpenSandbox lifetime, default `120`; normal trials still delete on completion unless retention is enabled |
| `YICLOUD_SANDBOX_READY_TIMEOUT_SEC` | Overall timeout for YiCloud Sandbox scheduling and composite-service health/TCP readiness polling, default `300` |
| `YICLOUD_SANDBOX_STATUS_LOG_INTERVAL_SEC` | Interval for Pending/state progress diagnostics, default `30` |
| `YICLOUD_SANDBOX_RETAIN_ON_START_FAILURE` | Debug-only switch that skips automatic deletion after environment start failure, default `0` |
| `YICLOUD_SANDBOX_RETAIN_AFTER_TRIAL` | Debug-only switch that retains a completed trial Sandbox until platform expiry, default `0` |
| `YICLOUD_SANDBOX_UPLOAD_BACKEND` | OpenSandbox Agent/task input transport: `http`, strict object-store staging `s3`, or S3-preferred staging `auto` with native HTTP fallback before delivery; default `http`, while selecting an S3 profile implies `auto` unless explicitly set to strict `s3`. In `auto`, users without write credentials can reuse anonymously readable objects and fall back to HTTP when an object is absent; every fallback emits a warning naming the attempted backend, fallback backend, artifact kind, phase, and target. A selected verifier runtime bundle requires `s3` or `auto` |
| `YICLOUD_SANDBOX_S3_PROFILE` | Project-local provider profile under `.s3-profiles/<name>`; selecting one implies the `auto` backend by default and atomically resolves the bucket, anonymous read origin, prefix, and optional sibling write config |
| `YICLOUD_SANDBOX_S3_CONFIG` | Optional s3cmd write configuration path available only to the Harbor runner; it is consulted when an immutable object is absent, never sent to a Sandbox, and may be omitted by read-only users |
| `YICLOUD_SANDBOX_S3_BUCKET` | Bucket for immutable Agent and task input objects |
| `YICLOUD_SANDBOX_S3_READ_ORIGIN` | Credential-free HTTP(S) bucket origin used for host-side anonymous object verification |
| `YICLOUD_SANDBOX_S3_PREFIX` | Versioned content-addressed object prefix, default `agent-fleet-upload/v1` |
| `YICLOUD_SANDBOX_S3_CACHE_ROOT` | H-local persistent cache for deterministic file and directory payloads |
| `YICLOUD_SANDBOX_S3_LOCK_ROOT` | H-local lock and publication index directory; never store it in S3 |
| `YICLOUD_SANDBOX_FAST_UPLOAD_ORIGIN` | Native upload origin authenticated by Sandbox token; empty uses the gateway-signed execd endpoint |
| `YICLOUD_SANDBOX_UPLOAD_TIMEOUT_SEC` | Native upload socket read timeout, default `1800`; the former S3 download timeout setting is unused |
| `YICLOUD_SANDBOX_S3_DIRECTORY_COMPRESSION` | Deterministic directory snapshot mode: `auto`, `none`, or `gzip`; default `auto` |
| `YICLOUD_SANDBOX_S3CMD` | s3cmd executable used by the Harbor runner; defaults to the pinned runner environment |
| `HARBOR_ONLINE_ANALYSIS` | Enables console-only online analysis, default `0` |
| `HARBOR_EARLY_STOP` | Stops the current SETA task on matching task-blocking online-analysis events when set to `1`, default `0` |
| `HARBOR_SUMMARY_ENABLED` | Automatically publishes `summary.md` after fixed benchmark completion; defaults to `1`, set `0` to disable |
| `HARBOR_ANALYZER_ENABLED` | Starts the Pi-backed analyzer from `start.sh` after the monitor is ready, defaults to `0` (opt-in) |
| `HARBOR_ANALYZER_MODE` | Analyzer launch mode, currently only `handover-follow` |
| `HARBOR_ANALYZER_OUTPUT_DIR` | Analyzer output directory, defaults to `<OUTPUT_PATH>/analyzer` |
| `HARBOR_ANALYZER_POLL_INTERVAL` | Analyzer handover polling interval in seconds, default `5` |
| `HARBOR_ANALYZER_TIMEOUT` | Per-task analyzer Pi timeout in seconds, default `900` |
| `HARBOR_ANALYZER_MAX_CONCURRENCY` | Maximum concurrent per-task analyzer Pi subprocesses, default `1` |

## RL Rollout Files

```text
Agents/utils/rl/
├── RL-env.sh                         # RL rollout defaults
├── rollout_remote_harbor.py          # Miles/Polar-compatible HTTP listener
├── run_rl_rollout_server.sh          # Listener lifecycle wrapper
├── ensure_rl_job_zellij.sh           # Per-submission zellij launcher
├── gen_rl_rollout_zellij_layout.sh   # Per-submission zellij layout generator
├── monitor_rl_rollout.sh             # RL job monitor pane
├── run_rl_rollout_worker.sh          # Queue worker that reuses harboropik.sh
├── rollout_worker_utils.py            # Request/result and monitor helpers
└── rl_dataset_worklist.py            # Dataset-to-task-list helper
```

## RL Rollout Variables

Set `ROLLOUT=1` to start the remote Harbor service instead of a fixed dataset
zellij run.  `env.sh` then sources `Agents/utils/rl/RL-env.sh` through
`RL_ENV_FILE`.

| Variable | Purpose |
| --- | --- |
| `RL_UTILS_DIR` | Directory containing rollout scripts, defaults to `Agents/utils/rl` |
| `RL_ENV_FILE` | Optional rollout config file, defaults to `$RL_UTILS_DIR/RL-env.sh` |
| `RL_HOST` / `RL_PORT` | Listener address for `/health`, `/datasets`, and `/run_trial` |
| `RL_DATASET_NAME` | Default dataset name exposed to RL callers |
| `RL_DATASET_ROOT` | Default dataset root used to resolve task ids |
| `RL_DATASET_ROOTS` | Comma-separated `name=path` aliases for additional datasets |
| `RL_AGENT` | Agent used by rollout workers: `claude-code`, `opencode`, or `pi` |
| `RL_MODEL_NAME` | Model name used when a request does not provide one |
| `RL_API_BASE` / `RL_API_KEY` | Model gateway defaults for rollout requests |
| `MODEL_REQUEST_CONFIG_JSON` | Trusted, versioned host-side model-request customization; version 1 supports `headers.set` and cannot be overridden by `/run_trial` |
| `RL_MODEL_INFO` / `RL_MAX_NEW_TOKENS` | Harbor model/token budgets applied to rollout tasks |
| `RL_MAX_TURNS` | Mapped to Harbor `max_turns` for claude-code rollout tasks |
| `RL_FORCE_BUILD` | Mapped to `HARBOR_FORCE_BUILD`; request `force_build` can override it |
| `RL_AGENT_TIMEOUT_MULTIPLIER` | Mapped to Harbor's agent timeout multiplier |
| `RL_LLM_TIMEOUT` / `RL_LLM_MAX_RETRIES` | Mapped into `llm_kwargs.timeout` and `llm_kwargs.max_retries` |
| `RL_TEMPERATURE` / `RL_TOP_P` / `RL_TOP_K` / `RL_MIN_P` | Mapped into rollout `llm_kwargs` sampling fields |
| `RL_COLLECT_ROLLOUT_DETAILS` / `RL_ENABLE_SUMMARIZE` | Mapped to claude-code agent kwargs in rollout mode |
| `RL_MAX_CONCURRENT` / `RL_WORKERS` | Worker count for each per-submission zellij session |
| `RL_QUEUE_DIR` | Shared queue root for rollout requests |
| `RL_JOB_QUEUE_ROOT` | Per-submission queue root |
| `RL_JOB_RUNTIME_ROOT` | Per-submission zellij runtime root |
| `RL_TRACE_LOG` | JSONL request/result event log with API keys removed |
| `RL_DYNAMIC_JOB_ZELLIJ` | Create one zellij session per Ray submission when enabled; rollout requests are rejected if this is disabled without another worker pool |

## Agent Variables

Claude Code specific defaults:

- `CLAUDE_CODE_VERSION`
- `HARBOR_ANTHROPIC_BASE_URL`
- `HARBOR_ANTHROPIC_AUTH_TOKEN`
- `HARBOR_ANTHROPIC_MODEL`
- `HARBOR_ANTHROPIC_DEFAULT_OPUS_MODEL`
- `HARBOR_ANTHROPIC_DEFAULT_SONNET_MODEL`
- `HARBOR_ANTHROPIC_DEFAULT_HAIKU_MODEL`
- `HARBOR_CLAUDE_CODE_SUBAGENT_MODEL`
- `HARBOR_CLAUDE_CODE_EFFORT_LEVEL`
- `HARBOR_CLAUDE_CODE_MAX_OUTPUT_TOKENS`
- `HARBOR_CC_HOOK_SOURCE`

OpenCode specific defaults:

- `OPENCODE_VERSION`
- `OPENCODE_PROVIDER`
- `OPENCODE_CONFIG_CONTENT`
- `TRACE_PLUGIN_OPENCODE_PLUGIN_SOURCE`
- `TRACE_PLUGIN_OPENCODE_HOOK_SOURCE`

Pi specific defaults:

- `PI_VERSION`
- `PI_PROVIDER`
- `PI_THINKING_LEVEL`
- `PI_MODELS_CONFIG`
- `PI_SETTINGS_CONFIG`

## Opik Plugin Submodule

The tracing plugin is linked as a Git submodule at
`third_party/agent-opik-plugin`, pinned by the repository gitlink. Initialize
it before running:

```bash
git submodule update --init --recursive
```

The runner checks these files when tracing is enabled:

```text
Claude Code:
  third_party/agent-opik-plugin/src/sii_opik_plugin/claude_code/claude_realtime_trace.py

OpenCode:
  third_party/agent-opik-plugin/harness/opencode/opik-trace.ts
  third_party/agent-opik-plugin/src/sii_opik_plugin/opencode/opencode_realtime_trace.py
```

## Execution Flow

1. `start.sh` sources `env.sh`, validates `AGENT`, initializes output directories, and prepares the task file.
2. `gen_harbor_zellij_layout.sh` writes a zellij layout with monitor and worker panes.
3. Each worker pane runs `run_harbor_worker.sh`.
4. Workers claim tasks from the shared queue and call `harboropik.sh`.
5. `harboropik.sh` composes the runtime and delegates structured event, JSON,
URL, and mount rendering to `harbor_shell_utils.py` before invoking Harbor
with Claude Code, OpenCode, or the cache-backed Pi adapter.
6. When every task is done or failed, `monitor_harbor.sh` uses
   `harbor_monitor_utils.py` to render summary statistics, writes
   `$OUTPUT_PATH/summary.txt`, stops the online analyzer, and exits when
   `HARBOR_ZELLIJ_CLOSE_ON_COMPLETE=1` (the default). With `0`, the final
   monitor pane remains open for inspection.

Native registry runs use the single-pane layout; `run_harbor_registry.sh`
wraps `harboropik.sh`, which writes the same summary path from Harbor's job
result. The wrapper exits automatically only when Harbor returns zero and an
aggregate result was found. It keeps failed or incomplete runs open for
diagnosis, while foreground `start.sh` prints the final summary and returns
the recorded Harbor status after Zellij exits. Runtime-preparation failures
are also recorded in `HARBOR_BENCHMARK_EXIT_FILE` before the diagnostic pane
is held open, so keeping the pane does not hide terminal state from external
controllers. If the marker itself cannot be published, the wrapper reports
the write failure and preserves the existing summary and failure-pane
diagnostics. If Harbor itself completed successfully, a marker-publication
failure becomes a nonzero wrapper exit but skips the permanent failure-pane
hold, so a successful run cannot hang solely because its marker is unwritable.
The wrapper also keeps a successful final pane open when the completion switch
is `0`.

RL rollout flow:

1. `ROLLOUT=1 start.sh` skips fixed dataset preparation and starts
   `Agents/utils/rl/run_rl_rollout_server.sh`.
2. `rollout_remote_harbor.py` accepts `/run_trial`, requires a top-level
   `ray_submission_id`,
   resolves the requested dataset task, and writes one request JSON into the
   matching per-submission queue.
3. `ensure_rl_job_zellij.sh` creates a
   `harbor-rollout-<agent>-<dataset>-<ray_submission_id>` zellij session for
   that submission if one is not already running.
4. `run_rl_rollout_worker.sh` claims queued requests, uses
   `rollout_worker_utils.py` for request parsing and LLM arguments, and calls
   `Agents/utils/common/Harbor/harboropik.sh`, preserving normal agent logs,
   local dependency cache behavior, Opik tracing, and timeout finalization.
5. The worker uses `rollout_worker_utils.py` to assemble the result JSON; the
   HTTP request returns that result.

RL rollout sessions are not governed by `HARBOR_ZELLIJ_CLOSE_ON_COMPLETE`.
Their monitor and worker panes are long-running because requests are queued
dynamically, so rollout session retirement requires a separate idle policy.

## Optional Harbor Monitor Diagnostics

When `HARBOR_ONLINE_ANALYSIS=1`, `start.sh` launches a tailer. For most
datasets it reads:

```text
<OUTPUT_PATH>/<task-id>-<task-name>.console.log
```

For `DATASET_NAME=seta`, it reads Harbor job logs instead:

```text
<OUTPUT_PATH>/jobs/**/job.log
```

`harboropik.sh` emits `[ONLINE_ENV]` JSON lines after deterministic setup
checks fail. The analyzer marks allowlisted fatal events as task-blocking and
reports raw text matches. By default this is report-only. For SETA only,
`HARBOR_EARLY_STOP=1` makes each worker stop its current task when the
online-analysis events file contains a matching `task_blocking=true` event for
that task. `RESET_RUN=1` clears the online-analysis state before restarting the
tailer so old task-blocking events are not reused. Opik observability failures
are excluded because they do not determine task execution status. The existing
Harbor monitor displays aggregated structured environment signals next to its
exception statistics. Agent exceptions remain in the existing exception
statistics section to avoid duplicate reporting.

Outputs:

```text
<OUTPUT_PATH>/online-analysis/environment-events.jsonl
<OUTPUT_PATH>/online-analysis/environment-summary.json
```

When the monitor is enabled, `start.sh` also starts
`scripts/analyzer_subagent.py --follow` after the monitor has produced
`monitor/analyzer-handover-latest.json`. The analyzer consumes that latest file
and `monitor/analyzer-handoffs/`, writes reports under `<OUTPUT_PATH>/analyzer`,
and remains outside the monitor's restart/stop decision logic.
