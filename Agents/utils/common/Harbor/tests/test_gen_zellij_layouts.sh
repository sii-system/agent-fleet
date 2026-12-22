#!/usr/bin/env bash
set -euo pipefail

HARBOR_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_TMP_DIR="$(mktemp -d)"
WRAPPER_PID=""

cleanup() {
  if [[ -n "$WRAPPER_PID" ]]; then
    kill "$WRAPPER_PID" 2>/dev/null || true
    wait "$WRAPPER_PID" 2>/dev/null || true
  fi
  rm -rf "$TEST_TMP_DIR"
}
trap cleanup EXIT

run_gen() {
  local script="$1"
  local out="$2"
  local total_workers="$3"
  env -i \
    PATH="/usr/bin:/bin:/usr/sbin:/sbin" \
    HOME="$TEST_TMP_DIR/home" \
    RUN_ID="layout-test" \
    OUTPUT_PATH="$TEST_TMP_DIR/run" \
    TOTAL_WORKERS="$total_workers" \
    HARBOR_NATIVE_CONCURRENCY="${4:-0}" \
    bash "$HARBOR_DIR/$script" "$out"
}

assert_no_empty_panes() {
  local layout="$1"
  python3 - "$layout" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
if re.search(r"pane\b[^{}]*\{\s*\}", text):
    raise SystemExit(f"empty pane block found in {sys.argv[1]}")
PY
}

assert_command_panes_close_on_exit() {
  local layout="$1"
  local expected_commands="$2"
  local commands close
  commands="$(grep -c 'command "' "$layout" || true)"
  close="$(grep -c 'close_on_exit true' "$layout" || true)"
  if [[ "$commands" -ne "$expected_commands" ]]; then
    echo "expected $expected_commands command panes in $layout, found $commands" >&2
    return 1
  fi
  if [[ "$close" -ne "$commands" ]]; then
    echo "expected close_on_exit true on every command pane in $layout: commands=$commands close_on_exit=$close" >&2
    return 1
  fi
  assert_no_empty_panes "$layout"
}

wait_for_wrapper_message() {
  local log="$1"
  local message="$2"
  local deadline=$((SECONDS + 10))
  until grep -q "$message" "$log" 2>/dev/null; do
    if ! kill -0 "$WRAPPER_PID" 2>/dev/null || [[ "$SECONDS" -ge "$deadline" ]]; then
      cat "$log" >&2
      echo "registry wrapper did not report: $message" >&2
      return 1
    fi
    sleep 0.1
  done
}

stop_wrapper() {
  kill "$WRAPPER_PID" 2>/dev/null || true
  wait "$WRAPPER_PID" 2>/dev/null || true
  WRAPPER_PID=""
}

assert_registry_wrapper_completion_policy() {
  local wrapper_dir="$TEST_TMP_DIR/registry-wrapper"
  local output="$TEST_TMP_DIR/registry-run"
  local log="$TEST_TMP_DIR/registry-wrapper.log"
  mkdir -p "$wrapper_dir"
  cp "$HARBOR_DIR/run_harbor_registry.sh" "$wrapper_dir/"
  cat > "$wrapper_dir/env.sh" <<'SH'
OUTPUT_PATH="${OUTPUT_PATH:?}"
HARBOR_ZELLIJ_CLOSE_ON_COMPLETE="${HARBOR_ZELLIJ_CLOSE_ON_COMPLETE:-1}"
HARBOR_ZELLIJ_KEEP_ON_FAILURE="${HARBOR_ZELLIJ_KEEP_ON_FAILURE:-1}"
HARBOR_BENCHMARK_EXIT_FILE="${HARBOR_BENCHMARK_EXIT_FILE:-$OUTPUT_PATH/harbor-benchmark.exit}"
harbor_prepare_agent_runtime() {
  return "${FAKE_PREP_STATUS:-0}"
}
printf() {
  if [[ "${FAKE_MARKER_PRINTF_FAILURE:-0}" == "1" ]]; then
    return 1
  fi
  builtin printf "$@"
}
export OUTPUT_PATH HARBOR_ZELLIJ_CLOSE_ON_COMPLETE HARBOR_ZELLIJ_KEEP_ON_FAILURE
export HARBOR_BENCHMARK_EXIT_FILE
SH
  cat > "$wrapper_dir/harboropik.sh" <<'SH'
#!/usr/bin/env bash
mkdir -p "$OUTPUT_PATH"
status="${FAKE_HARBOR_STATUS:-0}"
summary_status="${FAKE_SUMMARY_STATUS:-$([[ "$status" == "0" ]] && echo complete || echo failed)}"
printf 'status:      %s\nregistry summary\n' "$summary_status" > "$OUTPUT_PATH/summary.txt"
printf '%s\n' "$status" > "$HARBOR_BENCHMARK_EXIT_FILE"
exit "$status"
SH
  chmod +x "$wrapper_dir/harboropik.sh" "$wrapper_dir/run_harbor_registry.sh"

  local status=0
  mkdir -p "$output"
  rm -f "$output/harbor-benchmark.exit" "$output/summary.txt"
  FAKE_PREP_STATUS=9 HARBOR_ZELLIJ_KEEP_ON_FAILURE=0 OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 || status="$?"
  [[ "$status" -eq 1 ]]
  [[ "$(cat "$output/harbor-benchmark.exit")" == "1" ]]
  grep -q 'failed to prepare registry agent runtime' "$log"
  grep -q 'summary unavailable' "$log"

  : > "$log"
  rm -f "$output/harbor-benchmark.exit" "$output/summary.txt"
  FAKE_PREP_STATUS=9 HARBOR_ZELLIJ_KEEP_ON_FAILURE=1 OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 &
  WRAPPER_PID="$!"
  wait_for_wrapper_message "$log" 'Harbor failed; keeping this pane open'
  [[ "$(cat "$output/harbor-benchmark.exit")" == "1" ]]
  stop_wrapper

  local invalid_exit_parent="$output/not-a-directory"
  : > "$invalid_exit_parent"
  : > "$log"
  FAKE_PREP_STATUS=9 HARBOR_ZELLIJ_KEEP_ON_FAILURE=1 \
    HARBOR_BENCHMARK_EXIT_FILE="$invalid_exit_parent/harbor-benchmark.exit" \
    OUTPUT_PATH="$output" bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 &
  WRAPPER_PID="$!"
  wait_for_wrapper_message "$log" 'Harbor failed; keeping this pane open'
  grep -q 'failed to create Harbor completion directory' "$log"
  grep -q 'continuing failure diagnostics' "$log"
  grep -q 'summary unavailable' "$log"
  kill -0 "$WRAPPER_PID"
  stop_wrapper

  status=0
  : > "$log"
  FAKE_HARBOR_STATUS=0 HARBOR_ZELLIJ_KEEP_ON_FAILURE=0 \
    HARBOR_BENCHMARK_EXIT_FILE="$invalid_exit_parent/harbor-benchmark.exit" \
    OUTPUT_PATH="$output" bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 || status="$?"
  [[ "$status" -eq 1 ]]
  grep -q '^registry summary$' "$log"
  grep -q 'continuing failure diagnostics' "$log"

  status=0
  : > "$log"
  rm -f "$output/harbor-benchmark.exit" "$output/summary.txt"
  FAKE_PREP_STATUS=9 FAKE_MARKER_PRINTF_FAILURE=1 HARBOR_ZELLIJ_KEEP_ON_FAILURE=0 \
    OUTPUT_PATH="$output" bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 || status="$?"
  [[ "$status" -eq 1 ]]
  grep -q 'failed to write Harbor completion status' "$log"
  grep -q 'continuing failure diagnostics' "$log"
  [[ -z "$(find "$output" -maxdepth 1 -name 'harbor-benchmark.exit.tmp.*' -print -quit)" ]]

  local exit_target_dir="$output/exit-target-directory"
  local wrapper_status_file="$output/wrapper.status"
  mkdir -p "$exit_target_dir"
  : > "$log"
  rm -f "$wrapper_status_file"
  (
    local wrapper_status=0
    FAKE_HARBOR_STATUS=0 HARBOR_ZELLIJ_KEEP_ON_FAILURE=1 \
      HARBOR_BENCHMARK_EXIT_FILE="$exit_target_dir" \
      OUTPUT_PATH="$output" bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 \
      || wrapper_status="$?"
    echo "$wrapper_status" > "$wrapper_status_file"
  ) &
  WRAPPER_PID="$!"
  local deadline=$((SECONDS + 10))
  until [[ -s "$wrapper_status_file" ]]; do
    if [[ "$SECONDS" -ge "$deadline" ]]; then
      cat "$log" >&2
      echo "successful Harbor run hung after marker publication failed" >&2
      return 1
    fi
    sleep 0.1
  done
  wait "$WRAPPER_PID"
  WRAPPER_PID=""
  [[ "$(cat "$wrapper_status_file")" == "1" ]]
  grep -q 'Harbor completion target is a directory' "$log"
  grep -q 'continuing failure diagnostics' "$log"
  grep -q '^registry summary$' "$log"
  grep -q 'not keeping this pane open' "$log"
  ! grep -q 'Harbor failed; keeping this pane open' "$log"
  [[ -z "$(find "$exit_target_dir" -mindepth 1 -maxdepth 1 -print -quit)" ]]

  FAKE_HARBOR_STATUS=7 HARBOR_ZELLIJ_KEEP_ON_FAILURE=1 OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 &
  WRAPPER_PID="$!"
  wait_for_wrapper_message "$log" 'Harbor failed; keeping this pane open'
  grep -q '^registry summary$' "$log"
  grep -q 'Press Ctrl-q' "$log"
  [[ "$(cat "$output/harbor-benchmark.exit")" == "7" ]]
  stop_wrapper

  status=0
  : > "$log"
  FAKE_HARBOR_STATUS=7 HARBOR_ZELLIJ_KEEP_ON_FAILURE=0 OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 || status="$?"
  [[ "$status" -eq 7 ]]
  [[ "$(cat "$output/harbor-benchmark.exit")" == "7" ]]
  grep -q '^registry summary$' "$log"
  ! grep -q 'keeping this pane open' "$log"

  status=0
  FAKE_HARBOR_STATUS=0 OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 || status="$?"
  [[ "$status" -eq 0 ]]
  [[ "$(cat "$output/harbor-benchmark.exit")" == "0" ]]

  : > "$log"
  FAKE_HARBOR_STATUS=0 HARBOR_ZELLIJ_CLOSE_ON_COMPLETE=0 OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 &
  WRAPPER_PID="$!"
  wait_for_wrapper_message "$log" 'keeping final registry pane open'
  stop_wrapper

  : > "$log"
  FAKE_HARBOR_STATUS=0 FAKE_SUMMARY_STATUS=failed OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 &
  WRAPPER_PID="$!"
  wait_for_wrapper_message "$log" 'Harbor failed; keeping this pane open'
  [[ "$(cat "$output/harbor-benchmark.exit")" == "1" ]]
  stop_wrapper

  status=0
  : > "$log"
  FAKE_HARBOR_STATUS=0 FAKE_SUMMARY_STATUS=failed \
    HARBOR_ZELLIJ_KEEP_ON_FAILURE=0 OUTPUT_PATH="$output" \
    bash "$wrapper_dir/run_harbor_registry.sh" >"$log" 2>&1 || status="$?"
  [[ "$status" -eq 1 ]]
  [[ "$(cat "$output/harbor-benchmark.exit")" == "1" ]]
}

main() {
  local layout

  # Local layout: 10 workers exercises a single-column workers tab (must not
  # emit an empty right-hand pane that leaves an interactive shell running);
  # 12 workers exercises a two-column workers tab.
  layout="$TEST_TMP_DIR/local-layout-10.kdl"
  run_gen gen_harbor_zellij_layout.sh "$layout" 10 >/dev/null
  assert_command_panes_close_on_exit "$layout" 11

  layout="$TEST_TMP_DIR/local-layout.kdl"
  run_gen gen_harbor_zellij_layout.sh "$layout" 12 >/dev/null
  # 12 worker panes plus the monitor pane.
  assert_command_panes_close_on_exit "$layout" 13

  layout="$TEST_TMP_DIR/native-layout.kdl"
  run_gen gen_harbor_zellij_layout.sh "$layout" 500 1 >/dev/null
  assert_command_panes_close_on_exit "$layout" 2
  grep -q 'command "./monitor_harbor.sh"' "$layout"
  grep -q 'command "./run_harbor_registry.sh"' "$layout"
  ! grep -q 'command "./run_harbor_worker.sh"' "$layout"

  # Registry layout: a single harboropik.sh pane.
  layout="$TEST_TMP_DIR/registry-layout.kdl"
  run_gen gen_harbor_registry_zellij_layout.sh "$layout" 1 >/dev/null
  assert_command_panes_close_on_exit "$layout" 1
  grep -q 'command "./run_harbor_registry.sh"' "$layout"
  assert_registry_wrapper_completion_policy

  echo "ok"
}

main "$@"
