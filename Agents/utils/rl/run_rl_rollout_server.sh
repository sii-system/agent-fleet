#!/usr/bin/env bash
set -euo pipefail

RL_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HARBOR_SCRIPT_DIR="${HARBOR_SCRIPT_DIR:-$(cd "$RL_SCRIPT_DIR/../common/Harbor" && pwd)}"
DETACH_MODE=false
STOP_MODE=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dataset|--dataset-name|--output-root|--concurrency|--env|--port|--model-prefix|--trial-config)
      if [[ -z "${2:-}" || "$2" == --* ]]; then
        echo "[ERROR] $1 requires a value" >&2
        exit 2
      fi ;;
  esac
  case "$1" in
    --detach)        DETACH_MODE=true; shift ;;
    --stop)          STOP_MODE=true; shift ;;
    --dataset)
      DATASET_PATH="$(cd -- "$2" && pwd -P)"
      export DATASET_PATH RL_DATASET_ROOT="$DATASET_PATH"
      shift 2 ;;
    --dataset-name)  export RL_DATASET_NAME="$2"; shift 2 ;;
    --output-root)
      value="$2"
      [[ "$value" == /* ]] || value="$PWD/$value"
      export OUTPUT_ROOT="$value"
      shift 2 ;;
    --concurrency)   export RL_MAX_CONCURRENT="$2" RL_WORKERS="$2" HARBOR_N_CONCURRENT="$2"; shift 2 ;;
    --env)           export RL_ENVIRONMENT_TYPE="$2" HARBOR_ENVIRONMENT_TYPE="$2"; shift 2 ;;
    --port)          export RL_PORT="$2"; shift 2 ;;
    --model-prefix)  export RL_MODEL_PREFIX="$2"; shift 2 ;;
    --native)        export HARBOR_NATIVE_CONCURRENCY=1; shift ;;
    --no-native)     export HARBOR_NATIVE_CONCURRENCY=0; shift ;;
    --trial-config)
      value="$2"
      [[ "$value" == /* ]] || value="$PWD/$value"
      export RL_NATIVE_TRIAL_CONFIG="$value"
      shift 2 ;;
    -h|--help)
      cat <<'EOF'
Usage: bash Agents/utils/rl/run_rl_rollout_server.sh [options]

Options:
  --dataset <dir>         Harbor task directory (sets DATASET_PATH / RL_DATASET_ROOT)
  --dataset-name <name>   Registered dataset name (default: seta)
  --output-root <dir>     Fleet run output root (default: <repo>/runs)
  --concurrency <N>       Max concurrent trials (default: 16)
  --env <type>            Sandbox backend: opensandbox | runfield | docker
  --port <port>           Listener HTTP port (default: 19001)
  --model-prefix <prefix> Model prefix (e.g. anthropic)
  --native                Enable native TrialQueue (auto-builds TrialConfig if unset)
  --no-native             Use legacy per-worker Zellij mode
  --trial-config <file>   Explicit RL_NATIVE_TRIAL_CONFIG JSON
  --detach                Run listener in background and wait for /health
  --stop                  Stop the running RL rollout listener
EOF
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown option: $1 (use --help)" >&2
      exit 2
      ;;
  esac
done

export ROLLOUT=1
if [[ "$STOP_MODE" == true && "$DETACH_MODE" == true ]]; then
  echo "[ERROR] Choose either --stop or --detach" >&2
  exit 2
fi

# The cache and Harbor adapter must follow the rollout agent even when this
# server is invoked directly rather than through the Harbor start wrapper.
if [[ -n "${RL_AGENT:-}" ]]; then
  export AGENT="$RL_AGENT"
fi
. "$HARBOR_SCRIPT_DIR/env.sh"
if [[ ! "${RL_PORT:-19001}" =~ ^[1-9][0-9]{0,4}$ || "${RL_PORT:-19001}" -gt 65535 ]]; then
  echo "[ERROR] Expected a port between 1 and 65535" >&2
  exit 2
fi
# A direct --stop may run under a different RUN_ID. Keep custom PID and runtime paths.
if [[ -n "${OUTPUT_ROOT:-}" && -n "${RL_PORT:-}" &&
      "$RL_SERVER_PID_FILE" == "$OUTPUT_ROOT/${RUN_ID:-}/runtime/${AGENT:-}/rl-rollout-server.pid" ]]; then
  RL_SERVER_PID_FILE="$OUTPUT_ROOT/rl-rollout-server-$RL_PORT.pid"
fi

# Prevent a failed long-lived rollout UI process from filling the run disk.
ulimit -c 0 >/dev/null 2>&1 || true

server_is_running() {
  local pid="${1:-}"
  [[ -n "$pid" ]] && kill -0 "$pid" >/dev/null 2>&1
}

server_pid() {
  if [[ -f "$RL_SERVER_PID_FILE" ]]; then
    cat "$RL_SERVER_PID_FILE" 2>/dev/null || true
  fi
}

stop_server() {
  local pid
  pid="$(server_pid)"
  if server_is_running "$pid"; then
    kill "$pid" >/dev/null 2>&1 || true
    for _ in $(seq 1 10); do
      server_is_running "$pid" || break
      sleep 0.5
    done
    server_is_running "$pid" && kill -9 "$pid" >/dev/null 2>&1 || true
  fi
  rm -f "$RL_SERVER_PID_FILE"
}

require_trace_plugin_source() {
  local path="$1"
  if [[ ! -f "$path" ]]; then
    echo "trace plugin source missing: $path" >&2
    echo "initialize the repository submodules before starting the rollout listener" >&2
    return 1
  fi
}

validate_trace_plugin_source() {
  if [[ "$RL_AGENT" == "opencode" ]]; then
    # The custom OpenCode runner always uploads both files during install,
    # including when trace emission is disabled for the task.
    require_trace_plugin_source "$TRACE_PLUGIN_OPENCODE_PLUGIN_SOURCE" || return 1
    require_trace_plugin_source "$TRACE_PLUGIN_OPENCODE_HOOK_SOURCE" || return 1
  elif [[ "$RL_AGENT" == "claude-code" ]] \
    && [[ "$HARBOR_CC_OPIK_ENABLE_HOOK" == "1" ]]; then
    require_trace_plugin_source "$TRACE_PLUGIN_CLAUDE_HOOK_SOURCE"
  fi
}

if [[ "$STOP_MODE" == "true" ]]; then
  stop_server
  exit 0
fi

if [[ ! "${RL_MAX_CONCURRENT:-16}" =~ ^[1-9][0-9]*$ ]]; then
  echo "[ERROR] Expected positive concurrency" >&2
  exit 2
fi
if [[ "${HARBOR_NATIVE_CONCURRENCY:-0}" == 1 ]]; then
  validate_native_rollout_config || exit 2
fi

rollout_python="$(command -v python3 2>/dev/null || true)"
if [[ -z "$rollout_python" || ! -x "$rollout_python" ]]; then
  echo "python3 is required to start the rollout listener" >&2
  exit 1
fi

# Do not expose a healthy rollout endpoint that can only return empty traces.
validate_trace_plugin_source
if ! "$rollout_python" "$RL_SCRIPT_DIR/rollout_worker_utils.py" request-headers >/dev/null; then
  echo "invalid MODEL_REQUEST_CONFIG_JSON; listener was not started" >&2
  exit 1
fi

mkdir -p "$RL_TRIALS_DIR" "$RL_ACTIVE_DIR" "$RL_QUEUE_DIR/pending" "$RL_QUEUE_DIR/results" \
  "$RL_JOB_QUEUE_ROOT" "$RL_JOB_RUNTIME_ROOT" "$(dirname "$RL_TRACE_LOG")" "$(dirname "$RL_SERVER_PID_FILE")" "$RUNTIME_DIR"
touch "$RL_TRACE_LOG" "$RL_SERVER_LOG"

existing_pid="$(server_pid)"
if [[ "$DETACH_MODE" == "true" && -n "$existing_pid" ]]; then
  if server_is_running "$existing_pid"; then
    printf 'rl-rollout-server pid=%s port=%s\n' "$existing_pid" "$RL_PORT"
    exit 0
  fi
  rm -f "$RL_SERVER_PID_FILE"
fi

# Prepare the local dependency cache and Harbor/Opik runner before opening the
# RL listener.  Once Polar/Miles has assigned tasks, workers should only consume
# the prepared cache instead of blocking per request on package setup.
if ! harbor_prepare_agent_runtime; then
  echo "failed to prepare rollout agent runtime; listener was not started" >&2
  exit 1
fi

if [[ "${HARBOR_CC_WEB_MCP_ENABLED:-0}" == "1" ]]; then
  harbor_prepare_web_search_dataset "$RL_DATASET_NAME" "$RL_DATASET_ROOT"
fi

if [[ "$DETACH_MODE" == "true" ]]; then
  # The listener is intentionally not inside zellij. It owns port 19001; job
  # zellij sessions are created lazily per Ray submission.
  nohup setsid env -u ZELLIJ_SESSION_NAME TERM=xterm-256color bash -c \
    'cd "$1" && exec "$2" rollout_remote_harbor.py' \
    bash "$RL_SCRIPT_DIR" "$rollout_python" \
    >>"$RL_SERVER_LOG" 2>&1 &
  pid="$!"
  printf '%s\n' "$pid" >"$RL_SERVER_PID_FILE"

  for _ in $(seq 1 20); do
    if curl -fsS --max-time 2 "http://127.0.0.1:${RL_PORT}/health" >/dev/null 2>&1; then
      printf 'rl-rollout-server pid=%s port=%s\n' "$pid" "$RL_PORT"
      exit 0
    fi
    if ! server_is_running "$pid"; then
      echo "rl rollout server exited during startup; see $RL_SERVER_LOG" >&2
      exit 1
    fi
    sleep 0.5
  done

  echo "rl rollout server did not become healthy; see $RL_SERVER_LOG" >&2
  exit 1
fi

cd "$RL_SCRIPT_DIR"
exec "$rollout_python" rollout_remote_harbor.py
