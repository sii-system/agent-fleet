"""Consume the existing rollout queue with one native Harbor TrialQueue.

The host can supply a prepared Harbor TrialConfig or use the native RL defaults.
Request overrides are copied per trial, never written to process environment.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from collections.abc import Mapping
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from harbor.models.job.config import RetryConfig
from harbor.models.trial.config import TrialConfig
from harbor.trial.queue import TrialQueue
from harbor_environment_adapters.core.config import resolve_backend_plan
from harbor_environment_adapters.core.launch import verifier_environment
from harbor_shell_utils import readonly_mounts
from rollout_worker_utils import (
    build_llm_kwargs,
    build_request_headers,
    build_result,
    render_header_lines,
)

LOG = logging.getLogger(__name__)
NATIVE_BACKEND_IMPORTS = {
    backend: resolve_backend_plan({"HARBOR_ENVIRONMENT_TYPE": backend}).environment_spec
    for backend in ("opensandbox", "runfield")
}

_MIRROR_ENV_KEYS = (
    "PIP_INDEX_URL", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "NPM_CONFIG_REGISTRY",
    "GO111MODULE", "GOPROXY", "GOSUMDB", "RUSTUP_UPDATE_ROOT", "RUSTUP_DIST_SERVER",
    "CARGO_REGISTRY_REPLACE_WITH", "CARGO_REGISTRY_URL", "CARGO_SOURCE_CRATES_IO_REPLACE_WITH",
    "CARGO_SOURCE_MIRROR_REGISTRY", "CARGO_REGISTRIES_MIRROR_INDEX",
)
_CC_ENV_MAP = (
    ("HARBOR_LOCAL_CLAUDE_TGZ_URL", "HARBOR_LOCAL_CLAUDE_TGZ_URL"),
    ("HARBOR_LOCAL_WHEEL_SERVER_URL", "HARBOR_LOCAL_WHEEL_SERVER_URL"),
    ("HARBOR_CC_CLAUDE_TGZ_MOUNT_PATH", "CC_OPIK_CLAUDE_TGZ_PATH"),
    ("HARBOR_CC_PY_WHEEL_DIR_MOUNT_PATH", "CC_OPIK_PY_WHEEL_DIR"),
    ("HARBOR_CC_NPM_CACHE_MOUNT_PATH", "CC_OPIK_NPM_CACHE_DIR"),
)


class RolloutTrialConfig(TrialConfig):
    build_timeout_sec: int | None = None


class RolloutTrialQueue(TrialQueue):
    def _setup_hooks(self, trial):
        from trial_timeouts import apply_build_timeout

        super()._setup_hooks(trial)
        apply_build_timeout(trial, trial.config.build_timeout_sec)


def configure_trial(template: TrialConfig, request: dict, trials_dir: Path) -> TrialConfig:
    """Keep the prepared runtime/verifier; isolate task and model settings."""
    expected_import = NATIVE_BACKEND_IMPORTS.get(request["environment_type"])
    if (
        template.agent.name != "claude-code"
        or not expected_import
        or template.environment.import_path != expected_import
    ):
        raise ValueError("Native rollout requires Claude Code and a prepared environment matching the request backend")
    if request["dataset_name"] != os.environ["RL_DATASET_NAME"]:
        raise ValueError("Native rollout requires the prepared dataset/verifier runtime")
    if request["opik_project_name"] != os.environ.get("OPIK_PROJECT_NAME", ""):
        raise ValueError("Native rollout requires one Opik project per worker")
    data = template.model_dump(mode="python", context={"redact_sensitive_env": False})
    data.update(task={"path": request["task_path"]}, trial_name=request["request_file_id"],
                trials_dir=trials_dir, job_id=uuid5(NAMESPACE_URL, request["ray_submission_id"]))
    agent = data["agent"]
    agent["n_concurrent"] = None
    agent["model_name"] = model = request["model_name"]
    env = agent["env"]
    # Background task notifications can restart a finished print session.
    # Use Claude's own idle timer so a new turn cancels the pending exit.
    env.setdefault("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "1")
    env.setdefault("CLAUDE_CODE_EXIT_AFTER_STOP_DELAY", "3000")
    env.update(HARBOR_TASK_ID=request["task_id"], HARBOR_RUN_ID=request["ray_submission_id"],
               HARBOR_DATASET=request["dataset_name"], OPIK_PROJECT_NAME=request["opik_project_name"])
    for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
        env[key] = model
    headers = build_request_headers(os.environ.get("MODEL_REQUEST_CONFIG_JSON", ""), request["session_id"])
    env["ANTHROPIC_CUSTOM_HEADERS"] = render_header_lines(env.get("ANTHROPIC_CUSTOM_HEADERS", ""), headers)
    kwargs = agent["kwargs"]
    if request.get("api_base"):
        base = request["api_base"].rstrip("/").removesuffix("/chat/completions").removesuffix("/v1")
        kwargs["api_base"] = base + "/v1/chat/completions"
        env["ANTHROPIC_BASE_URL"] = os.environ.get("ANTHROPIC_BASE_URL") or base
    kwargs.setdefault("llm_kwargs", {}).update(json.loads(build_llm_kwargs([
        str(request.get(key, os.environ.get(f"RL_{key.upper()}", "")))
        for key in ("temperature", "top_p", "top_k", "min_p", "llm_timeout", "llm_max_retries")
    ], json.dumps(headers))))
    for key in ("max_new_tokens", "max_turns", "model_info", "collect_rollout_details", "enable_summarize"):
        if key in request:
            value = request[key]
            if isinstance(value, str):
                value = json.loads(value)
            kwargs[key] = value
    if "claude_code_max_output_tokens" in request:
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(request["claude_code_max_output_tokens"])
    for key, target, factor in (("llm_timeout", "API_TIMEOUT_MS", 1000),
                                 ("llm_max_retries", "CLAUDE_CODE_MAX_RETRIES", 1)):
        if key in request:
            env[target] = str(int(float(request[key]) * factor))
    if "agent_timeout_multiplier" in request:
        data["agent_timeout_multiplier"] = float(request["agent_timeout_multiplier"])
    if "force_build" in request:
        data["environment"]["force_build"] = str(request["force_build"]).lower() in {"1", "true", "yes", "on"}
    config = RolloutTrialConfig.model_validate(dict(data, build_timeout_sec=request.get("build_timeout_sec")))
    if "agent_timeout_sec" in request:
        from trial_timeouts import set_agent_timeout

        set_agent_timeout(config, request["agent_timeout_sec"])
    return config


async def serve(template: TrialConfig, root: Path, trials: Path, limit: int) -> None:
    queue = RolloutTrialQueue(n_concurrent=limit, retry_config=RetryConfig(max_retries=0))
    pending, active, results = (root / name for name in ("pending", "active", "results"))
    for directory in (pending, active, results, trials):
        directory.mkdir(parents=True, exist_ok=True)
    if any(active.glob("*.json")):
        raise RuntimeError("Unfinished requests exist; reconcile their sandboxes before restarting")
    stopping = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stopping.set)

    async def run(path: Path) -> None:
        request = json.loads(path.read_text())
        output = results / path.name
        result_file = None
        reward, error, code = "", "", 0
        try:
            config = configure_trial(template, request, trials)
            LOG.info("start request=%s task=%s", request["request_id"], request["task_id"])
            result = await queue.submit(config)
            result_file = trials / config.trial_name / "result.json"
            if not result_file.is_file():
                raise RuntimeError("Harbor returned without persisting the trial result")
            if result.verifier_result and result.verifier_result.rewards:
                reward = str(result.verifier_result.rewards.get("reward", ""))
            if result.exception_info:
                error = result.exception_info.exception_type
        except Exception as exc:
            LOG.exception("Native rollout request failed: %s", request["request_id"])
            error, code = type(exc).__name__, 1
        build_result(path, result_file, str(trials / request["request_file_id"] / "trial.log"),
                     reward, error, code, output, "failed" if error else "completed")
        path.unlink()
        LOG.info("finish request=%s reward=%s exception=%s", request["request_id"], reward, error)

    tasks: set[asyncio.Task] = set()
    try:
        while not stopping.is_set():
            for task in list(tasks):
                if task.done():
                    tasks.remove(task)
                    task.result()
            available = limit - len(tasks)
            if available:
                # Request files retain their write time when published by atomic rename.
                # A listener timeout may remove a pending file during either scan or claim.
                queued = []
                for path in pending.glob("*.json"):
                    try:
                        queued.append((path.stat().st_mtime_ns, path))
                    except FileNotFoundError:
                        continue
                for _, path in sorted(queued):
                    target = active / path.name
                    try:
                        path.rename(target)
                    except FileNotFoundError:
                        continue
                    tasks.add(asyncio.create_task(run(target)))
                    if len(tasks) == limit:
                        break
            try:
                await asyncio.wait_for(stopping.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
    finally:
        # Stop admission first; keep native cleanup/result persistence for in-flight trials.
        if tasks:
            await asyncio.gather(*tasks)


def _configure_opensandbox(
    environ: Mapping[str, str], agent_env: dict[str, str], verifier_env: dict[str, str],
) -> list[dict[str, object]]:
    """Bind host-prepared files and pass their guest paths to the right process."""
    mounts = []
    for prefix in ("HARBOR_CC_CLAUDE_TGZ", "HARBOR_CC_PY_WHEEL_DIR"):
        source = environ.get(f"{prefix}_SOURCE")
        target = environ.get(f"{prefix}_MOUNT_PATH")
        if source and target:
            mounts.append((Path(source), target, "exists"))
    if node_url := environ.get("HARBOR_CC_NODE_DIST_URL"):
        agent_env["CC_NODE_DIST_URL"] = node_url

    def required_file(prefix: str) -> str:
        source = Path(environ.get(f"{prefix}_SOURCE", ""))
        if not source.is_file():
            raise ValueError(f"{prefix}_SOURCE must point to a prepared file")
        target = environ[f"{prefix}_MOUNT_PATH"]
        mounts.append((source, target, "always"))
        return target

    if environ.get("HARBOR_CC_WEB_MCP_ENABLED") == "1":
        agent_env["CC_WEB_MCP_PATH"] = required_file("HARBOR_CC_WEB_MCP")
        agent_env["EXA_API_KEY"] = environ["EXA_API_KEY"]
    bundle = environ.get("VERIFIER_RUNTIME_BUNDLE_ID", "none")
    if bundle != "none":
        root = environ["VERIFIER_RUNTIME_BUNDLE_ROOT"]
        verifier_env.update(
            HARBOR_VERIFIER_RUNTIME_BUNDLE_ID=bundle,
            HARBOR_VERIFIER_RUNTIME_BUNDLE_ARCHIVE=required_file("VERIFIER_RUNTIME_BUNDLE_ARCHIVE"),
            HARBOR_VERIFIER_RUNTIME_BUNDLE_ROOT=root,
            HARBOR_VERIFIER_PYTHON=f"{root}/bin/python",
        )
    return readonly_mounts(mounts)


def build_default_trial_config(environ: Mapping[str, str]) -> TrialConfig:
    """Synthesize a default native TrialConfig from host rollout env vars."""
    backend = environ.get("RL_ENVIRONMENT_TYPE") or environ.get("HARBOR_ENVIRONMENT_TYPE")
    if environ.get("RL_AGENT", "claude-code") != "claude-code" or backend not in NATIVE_BACKEND_IMPORTS:
        raise ValueError("Native rollout requires Claude Code with OpenSandbox or Runfield")
    # Never forward a benchmark provider key to a per-request RL endpoint.
    token = environ.get("AGENT_FLEET_PROXY_AUTH_SECRET", environ.get("RL_API_KEY"))
    if not token or not token.strip() or token == "xxx":
        raise ValueError("Set AGENT_FLEET_PROXY_AUTH_SECRET to the same value as the RL proxy")
    mirrors = {k: environ[k] for k in _MIRROR_ENV_KEYS if environ.get(k)}
    agent_env = {
        **mirrors,
        **{dst: environ[src] for src, dst in _CC_ENV_MAP if environ.get(src)},
        "ANTHROPIC_AUTH_TOKEN": token,
        "API_TIMEOUT_MS": str(int(float(environ.get("RL_LLM_TIMEOUT", "900")) * 1000)),
        "CLAUDE_CODE_MAX_RETRIES": environ.get("RL_LLM_MAX_RETRIES", "0"),
        "CC_OPIK_ENABLE_HOOK": "false",
        "CLAUDE_CODE_DISABLE_AUTOUPDATER": environ.get("HARBOR_CLAUDE_CODE_DISABLE_AUTOUPDATER", "1"),
        "CLAUDE_CODE_EFFORT_LEVEL": environ.get("HARBOR_CLAUDE_CODE_EFFORT_LEVEL", "max"),
    }
    if environ.get("RL_CLAUDE_CODE_MAX_OUTPUT_TOKENS"):
        agent_env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = environ["RL_CLAUDE_CODE_MAX_OUTPUT_TOKENS"]
    kwargs = {key: environ[name] for key, name in (
        ("version", "CLAUDE_CODE_VERSION"),
        ("disallowed_tools", "HARBOR_DISALLOWED_TOOLS"),
        ("append_system_prompt", "HARBOR_APPEND_SYSTEM_PROMPT"),
    ) if environ.get(name)}
    for name in ("max_turns", "max_new_tokens", "model_info", "collect_rollout_details", "enable_summarize"):
        value = environ.get("RL_" + name.upper())
        if value:
            kwargs[name] = json.loads(value)
    verifier_env = mirrors | verifier_environment(environ)
    environment: dict[str, object] = {"import_path": NATIVE_BACKEND_IMPORTS[backend]}
    if backend == "opensandbox":
        environment["mounts"] = _configure_opensandbox(environ, agent_env, verifier_env)
    return TrialConfig.model_validate({
        "task": {"path": environ.get("RL_DATASET_ROOT", ".")},
        "timeout_multiplier": float(environ.get("HARBOR_TIMEOUT_MULTIPLIER", "3")),
        "agent_setup_timeout_multiplier": float(environ.get("HARBOR_AGENT_SETUP_TIMEOUT_MULTIPLIER", "20")),
        "agent": {"name": "claude-code", "model_name": environ.get("RL_MODEL_NAME", "policy"),
                  "kwargs": kwargs, "env": agent_env},
        "environment": environment,
        "verifier": {"env": verifier_env},
    })


def load_trial_template(environ: Mapping[str, str]) -> TrialConfig:
    if path := environ.get("RL_NATIVE_TRIAL_CONFIG"):
        return TrialConfig.model_validate_json(Path(path).read_text())
    return build_default_trial_config(environ)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    template = load_trial_template(os.environ)
    if template.install_only or template.verifier.disable:
        raise ValueError("Native RL requires agent execution and verification")
    if template.environment.import_path not in NATIVE_BACKEND_IMPORTS.values():
        raise ValueError("Native RL requires a prepared YiCloud OpenSandbox or Runfield provider")
    if template.agent.env.get("CC_OPIK_ENABLE_HOOK", "false").lower() != "false":
        raise ValueError("Native rollout supports Harbor-side Opik; realtime hook replay is not yet supported")
    from opik_trace_gate import opik_tracing_enabled
    tracing = opik_tracing_enabled()
    if tracing:
        from opik.integrations.harbor import track_harbor
        track_harbor(project_name=os.environ["OPIK_PROJECT_NAME"])
    try:
        asyncio.run(serve(template, Path(os.environ["RL_QUEUE_DIR"]), Path(os.environ["JOBS_ROOT"]),
                          int(os.environ["RL_MAX_CONCURRENT"])))
    finally:
        if tracing:
            import opik
            opik.flush_tracker()


if __name__ == "__main__":
    main()
