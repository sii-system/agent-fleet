# Harbor Random Bench Nightly on Runfield

[Harbor Random Bench Nightly](workflows/harbor-self-hosted-nightly.yml) runs
via manual dispatch (`workflow_dispatch`; its cron schedule is currently
disabled). It defaults to sampling up to 10 CPU tasks from one benchmark and
serializes Runfield runs because they share the `agent-fleet-nightly` project.

1. **Prepare** records the cleanup target before any registry write. A bare-metal
   runner exports the sample, ensures project access and uploads its images
   with Docker Buildx and Skopeo.
2. **Benchmark** downloads the same `dataset/`, `tasks.txt` and `project` on a
   container runner. It checks prebuilt image hashes and runs Harbor in the
   foreground for up to 450 minutes. Check the health gate and summary in
   Actions. Task definitions expire after one day and redacted logs after 14.
3. **Cleanup** runs even after failure once the target is recorded. It validates
   repository ownership and SHA-256 digests, deletes all image artifacts in
   the project and verifies that none remain. The project stays in place.
   Cleanup has ten minutes overall and two minutes per image. For
   `503 usage_unavailable`, check the registry's `usage_controllers` before retrying.

## Manual dispatch

In Actions, choose **Harbor Random Bench Nightly → Run workflow**, or run

```bash
gh workflow run harbor-self-hosted-nightly.yml -f backend=runfield \
  -f benchmark=aime/aime -f sample=2 -f workers=2
```

Leave `benchmark` blank for random selection. Set `sample` to 1–20 or supply
`tasks` as up to 20 comma-separated names with an explicit benchmark.
Choose `agent=claude-code` (default) or `opencode`. Use **Re-run all jobs**
to rebuild the sample. Manual `backend=docker` skips Runfield upload and
cleanup and defaults to 20 tasks.

## Selection rules

Run `python3 .github/scripts/runfield_nightly_catalog.py --list` for Runfield.
Add `--backend docker` for Docker or `--include-replay` for explicit choices.
Smith requires a mounted dataset on the selection host. Runfield excludes
Compose and accelerator tasks.

- **Replay only** (`REPLAY_ONLY`) covers `harveyai/lab`,
  `snorkel-ai/senior-swe-bench-v2026.06`, `abundant/swe-marathon` and
  `orca-bench/orca-bench`. Their judges need additional models or credentials.
- **Docker only** (`DOCKER_ONLY`) covers `datacurve/deep-swe`,
  `datacurve/deep-swe-1-1`, `sierra-research/tau3-bench`,
  `android-bench/android-bench` and `orca-bench/orca-bench`. Orca requires
  explicit dispatch on Docker.

## Local canary

**Reserve the project first.** Local runs bypass Actions concurrency. The
exit trap deletes every image in `agent-fleet-nightly`, including leftovers.
Run from the repo root in Bash with direct Docker access, Buildx, Skopeo,
Zellij and the pinned Harbor runner. Export `RUNFIELD_USER`, `RUNFIELD_PASSWORD`,
`BASE_URL`, `API_KEY` and `MODEL` or load them from `config.local.env`.

```bash
(
  set -euo pipefail
  source scripts/config_loader.sh
  agent_fleet_load_config "$PWD"
  export HARBOR_RUNNER_HOST_DIR="$HOME/.cache/agent-fleet/random-nightly-runner"
  export HARBOR_RUNNER_IMAGE_DIR="$HARBOR_RUNNER_HOST_DIR/no-image"
  export HARBOR_NIGHTLY_PYTHON="$HARBOR_RUNNER_HOST_DIR/bin/python"
  export BENCHMARK=aime/aime AGENT=claude-code TOTAL_WORKERS=2
  export HARBOR_ZELLIJ_CLOSE_ON_COMPLETE=1 HARBOR_ZELLIJ_KEEP_ON_FAILURE=0
  [[ -x "$HARBOR_NIGHTLY_PYTHON" ]]
  BASE_URL_RAW="$BASE_URL" python3 .github/scripts/harbor_nightly_preflight.py --agent "$AGENT"
  selection="$(mktemp -d "${TMPDIR:-/tmp}/nightly.XXXXXXXX")"
  export RUN_ID="nightly-local-${selection##*.}"
  ZELLIJ_SESSION_NAME="$(python3 .github/scripts/harbor_nightly_session.py "$RUN_ID")"
  export OUTPUT_PATH="$PWD/runs/$RUN_ID" ZELLIJ_SESSION_NAME
  registry=(--endpoint http://10.254.73.22:8080 --allow-insecure-http --project agent-fleet-nightly)
  cleanup_canary() {
    local status=$?
    zellij kill-session "$ZELLIJ_SESSION_NAME" 2>/dev/null || true
    zellij delete-session "$ZELLIJ_SESSION_NAME" 2>/dev/null || true
    python3 .github/scripts/harbor_nightly_cleanup.py --run-dir "$OUTPUT_PATH" --run-id "$RUN_ID" || status=1
    python3 .github/scripts/runfield_registry_project.py "${registry[@]}" \
      --delete-artifacts --require-project agent-fleet-nightly || status=1
    exit "$status"
  }
  trap cleanup_canary EXIT
  "$HARBOR_NIGHTLY_PYTHON" .github/scripts/runfield_sync_nightly_images.py \
    "${registry[@]}" --benchmark "$BENCHMARK" --random --sample 2 --export-dir "$selection"
  bash .github/scripts/runfield_nightly_launch.sh "$selection"
)
```
