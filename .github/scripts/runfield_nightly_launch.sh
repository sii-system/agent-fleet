#!/usr/bin/env bash
set -euo pipefail

# A materialization contains only the sampled tasks plus their registry project.
# Run from the repository root with the model and controller credentials exported.
source scripts/config_loader.sh
agent_fleet_load_config "$PWD"
runner_dir="${HARBOR_RUNNER_DIR:-${HARBOR_RUNNER_HOST_DIR:-$HOME/.local/share/agent-fleet/harbor-runner}}"
runner_python="${HARBOR_NIGHTLY_PYTHON:-$runner_dir/bin/python}"
[[ -x "$runner_python" ]] || runner_python=python3
session="${ZELLIJ_SESSION_NAME:-${RUN_ID:-${HARBOR_ZELLIJ_SESSION_NAME:-}}}"
if [[ -n "$session" ]]; then
  ZELLIJ_SESSION_NAME="$("$runner_python" .github/scripts/harbor_nightly_session.py "$session")"
  export ZELLIJ_SESSION_NAME
fi
proxy_keys="$("$runner_python" .github/scripts/runfield_proxy.py)"
while read -r key; do
  [[ -z "$key" ]] || unset "$key"
done <<< "$proxy_keys"
selection="${1:?provide the materialization directory}"
shift
selection="$(cd "$selection" && pwd)"
: "${RUNFIELD_USER:?Runfield requires RUNFIELD_USER}" "${RUNFIELD_PASSWORD:?Runfield requires RUNFIELD_PASSWORD}"
: "${BENCHMARK:?provide the original nightly benchmark ID}"
export AGENT="${AGENT:-claude-code}" TOTAL_WORKERS="${TOTAL_WORKERS:-1}"
export HARBOR_N_CONCURRENT="$TOTAL_WORKERS" HARBOR_NATIVE_CONCURRENCY=0
export HARBOR_TASK_IMAGE_CACHE_ROOT="${HARBOR_TASK_IMAGE_CACHE_ROOT:-$HOME/.cache/agent-fleet/runfield-nightly}"
export RUNFIELD_CONTROLLER_ENDPOINT=http://10.254.73.22:8080 RUNFIELD_CONTROLLER_ALLOW_INSECURE_HTTP=1
export NO_PROXY="${NO_PROXY:-${no_proxy:-}},10.254.73.22,10.254.64.21"
export no_proxy="$NO_PROXY"
export HARBOR_ENVIRONMENT_TYPE=runfield HARBOR_TASK_IMAGE_REGISTRY_TYPE=runfield
export HARBOR_TASK_IMAGE_REQUIRE_PREBUILT=1 HARBOR_TASK_IMAGE_VALIDATE_HASH=1 HARBOR_FORCE_BUILD=0
export HARBOR_OPENSANDBOX_IMAGE_REF="" HARBOR_OPENSANDBOX_BUNDLE_MANIFEST=""
export YICLOUD_HARBOR_HOST="${RUNFIELD_CONTROLLER_ENDPOINT#http://}" YICLOUD_HARBOR_TLS_VERIFY=0
export YICLOUD_HARBOR_USERNAME="$RUNFIELD_USER" YICLOUD_HARBOR_PASSWORD="$RUNFIELD_PASSWORD"
export YICLOUD_HARBOR_PROJECT="$(<"$selection/project")"
export HARBOR_TASK_IMAGE_BENCHMARK="$BENCHMARK" HARBOR_VERIFIER_BENCHMARK="$BENCHMARK"
export HARBOR_INCLUDE_TASKS="" TASK_SOURCE_FILE="$selection/tasks.txt"
export DATASET_PATH="$selection/dataset"
[[ -s "$TASK_SOURCE_FILE" && -d "$DATASET_PATH" && -n "$YICLOUD_HARBOR_PROJECT" ]]
export CLAUDE_CODE_VERSION="${CLAUDE_CODE_VERSION:-2.1.90}" OPENCODE_VERSION="${OPENCODE_VERSION:-1.19.5}"
case "$AGENT" in
  claude-code) version="$CLAUDE_CODE_VERSION" ;;
  opencode) version="$OPENCODE_VERSION" ;;
  *) echo "Unsupported agent: $AGENT" >&2; exit 2 ;;
esac
RUNFIELD_TOOLKITS="$(
  python3 .github/scripts/runfield_resolve_toolkits.py \
    --endpoint "$RUNFIELD_CONTROLLER_ENDPOINT" \
    --agent "$AGENT" --version "$version" --configured "${RUNFIELD_TOOLKITS:-}"
)"
export RUNFIELD_TOOLKITS
exec scripts/run_fleet.sh --taskset "$DATASET_PATH" --agent "$AGENT" --workers "$TOTAL_WORKERS" \
  --task "$(paste -sd, "$TASK_SOURCE_FILE")" "$@"
