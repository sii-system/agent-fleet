# Self-hosted Harbor nightly operations

Scheduled triggers for both Runfield nightly workflows are currently disabled;
run them manually via `workflow_dispatch`. The
[random nightly](harbor-runfield-nightly.md) defaults to sampling 10 tasks from
one benchmark on Runfield. Manual runs can also select Docker (20 tasks by
default) or set a sample size of 1–20 on either backend.
`harbor-e2e-validation.yml` runs Runfield-compatible Terminal-Bench 2.1 tasks
on Runfield using prebuilt images from the separate `terminal-bench21` project.
Manual dispatch defaults to the four-task Runfield canary (or all 86
Runfield-compatible tasks via `tasks=all`) and offers opt-in bare-metal Docker
(`backend=docker`, with the full 89-task set via `tasks=all`).

The random nightly excludes registry tasks whose published `environment.gpus`
is greater than zero before sampling. CPU tasks from mixed benchmarks remain
eligible. If the eligible pool is smaller than the requested sample, the
nightly runs the whole pool and checks completion against that count.
Selection fails if no tasks qualify. Explicit replays reject GPU tasks before
Harbor starts. The filter reads the resolved dataset version's metadata
without downloading task archives or images.

Both workflows enable the Pi-backed Harbor Analyzer with
`HARBOR_ANALYZER_ENABLED=1`. It uses the existing
nightly gateway credentials and model unless analyzer-specific overrides are
configured, adding model requests and analysis time. Analyzer reports are
included under `analyzer/` in the run artifacts and feed the published
`summary.md`. This is separate from the console-only `HARBOR_ONLINE_ANALYSIS`
setting.

## Model availability

Both workflows use the `self-hosted-env` environment:

- `LLM_REVIEW_BASE_URL`: gateway API endpoint.
- `LLM_REVIEW_API_KEY`: gateway credential (secret).
- `HARBOR_NIGHTLY_MODEL`: optional nightly-specific model name. When unset,
  the workflows fall back to `LLM_REVIEW_MODEL`.

Both workflows pass the gateway through `BASE_URL` and `API_KEY`. The shared
Harbor environment also defaults verifier `OPENAI_API_KEY` to `API_KEY` and
`OPENAI_BASE_URL` / `OPENAI_API_BASE` to the normalized API root plus `/v1`.
This includes SWE Atlas Q&A's required `OPENAI_API_BASE` placeholder. Explicit
provider settings, including empty values, take precedence; no separate
nightly verifier secret is needed.

Prefer a maintained gateway alias over a short-lived deployment ID when the
provider offers one for the intended model. Confirm that the credential can
use that alias before changing it. The nightly-specific variable lets the
nightlies use a different deployment without changing PR-review routing.

Before setup or benchmark execution, both workflows send a small completion
request to the configured model. They check chat completions for summaries
and additionally the Messages route for Claude Code. Authentication, missing
model, and invalid response failures stop the job immediately; connection
failures, HTTP 408/429, and server failures have at most three attempts per
route. The step has a three-minute ceiling. Response bodies and credentials
are not logged.

A model that disappears mid-run can still fail trials. The preflight checks
availability at startup.

The random nightly checks LAB's pinned Claude Sonnet 4.6 judge on the Messages
route. The verifier uses the run gateway by default. Set the paired
`HARBOR_NIGHTLY_VERIFIER_BASE_URL` and `HARBOR_NIGHTLY_VERIFIER_API_KEY`
when a separate gateway serves the judge. Keep the preflight model in sync
with the dataset's `tests/judge.toml` if the benchmark updates its judge.

After selection, the random nightly forwards the already-checked run's
`BASE_URL`, `MODEL`, and `API_KEY` to Atlas's judge and Tau3's simulator/judge
through `OPENAI_*`, `EVAL_MODEL`, and `TAU2_*` settings. This makes no additional
model requests by default. Explicit role-model environment settings or the
optional `HARBOR_NIGHTLY_VERIFIER_BASE_URL` / `HARBOR_NIGHTLY_VERIFIER_API_KEY`
pair are checked only when they differ from the run configuration; identical
overrides are checked once. Settings are published after all checks pass.

Tau3 uses an `openai/` SDK prefix while sending the original model ID, and
avoids its implicit GPT-specific reasoning parameter for custom aliases.
Explicit user arguments are preserved. Scores reflect the selected evaluation
models, which may differ from the benchmark's prescribed defaults.

For fixed benchmark runs, the shared launcher passes the active model gateway
hostname through Harbor's `--allow-agent-host`. This lets agent model requests
reach the configured gateway when a task uses `no-network` or an allowlist that
excludes it. For example, Snorkel tasks can allow `api.portkey.ai` while the
nightly uses a different gateway; Datacurve tasks can disable agent network
access entirely.
Host preflight can pass in both cases while in-task model calls reset.

The exception applies only during agent execution. Harbor preserves existing
task allowlist entries and verifier policies; public agent policies remain
public. Only the selected model provider's configured hostname is added,
without URL credentials, ports, paths, or unused provider endpoints. This
does not address provider rate limits or model/input compatibility errors.

Automatic gateway exceptions are disabled for `ROLLOUT=1`: `/run_trial`
payloads may supply an endpoint, which must not grant new network access.
Pi's `NO_PROXY` and `no_proxy` entries use the same selected model host as the
fixed-run exception, including explicit provider configuration overrides.
Malformed provider JSON stops launch with a sanitized error rather than
allowing a guessed host; the agent needs valid provider configuration to run.

Fixed OpenCode runs require `options.baseURL` in the selected provider's
`OPENCODE_CONFIG_CONTENT`. The default custom-provider configuration supplies
it automatically. For explicit built-in provider configurations, set the
actual API endpoint: providers such as MiniMax can ignore the Anthropic
gateway variable. A missing override stops launch with a configuration hint
and adds no exception for an unused gateway. For example:

```json
{"provider":{"minimax":{"options":{"baseURL":"https://api.example.invalid/v1"}}}}
```

The random catalog currently excludes GAIA because the nightly model supports
text input only. On 2026-10-07, GAIA image reads received HTTP 400 with
`Model only supports text input`; text-only preflight requests still passed.
Re-add GAIA only after configuring a model that accepts image content through
the agent's API route and verifying a representative image task. That run
also had three agent timeouts; removing the image incompatibility alone does
not establish that all tasks will complete within their time budgets.

## Pinned runtime preparation

Configure package sources and `UV_HTTP_TIMEOUT` on each runner. Keep
`PIP_INDEX_URL`, `UV_INDEX_URL`, `UV_DEFAULT_INDEX`, and
`HARBOR_TASK_IMAGE_PIP_INDEX_URL` aligned when they should use the same index.
Managed hosts store these in `/etc/agent-fleet/nightly-downloads.env` and the
runner's `.env`; their job hook exports values through `GITHUB_ENV`.
Workflows inherit them. Update the hook or restart the runner when idle to
activate changes; editing a service environment file does not update a listener.

Claude setup reuses installed curl, Bash, ps, and pgrep. If packages are needed,
it applies explicit `HARBOR_APT_*_MIRROR` settings through the task's Python and
bounds APT retries/timeouts. Other repositories, source options/signatures, and
credential-bound sources are preserved. Build-only gateway routing is separate.

Both workflows bind `HARBOR_CLAUDE_CODE_DIR` to their checked-out source. A
service-level override must not route a new checkout through an older runtime
copy: the October 22–25 runs used a legacy `.tar.xz` installer against a gzip
dependency cache. Docker installations also replace unsupported existing Node
versions from the portable cache, even when the image already supplies npm.

Both workflows call `Agents/utils/common/Harbor/setup_runner_env.sh` during
prerequisite validation and export their own runner directories under
`RUNNER_TEMP`. Setup refreshes stale package pins before workload startup,
which only validates the environment. The TB nightly previously reused a
host runner with `yicloud-sdk-python==0.3.1` after the repository pin advanced
to `0.4.1`, preventing every trial from starting.

Some task images, including RuneBench, already contain a native Claude
executable at `~/.local/bin/claude`. The Claude installer moves that entry
into a temporary backup before installing Harbor's pinned npm package.
Without this step npm returned `EEXIST`, causing all 20 sampled RuneBench
tasks on 2026-10-07 to fail during agent setup.

### RuneBench verifier PATH

The RuneBench image installs Bun under `/root/.bun/bin`. Docker verifier
execution prepends the runner's offline uv tools inside the container shell,
preserving the image PATH and any explicit task PATH. Replacing PATH with
generic system directories hid Bun on 2026-10-13: all 20 sampled verifier
scripts failed with `bun: command not found` and produced no rewards. The
same run also had 17 agent timeouts; restoring scoring does not resolve those
timeouts or establish model success.

### SWE Atlas image startup

`ghcr.io/scaleapi/swe-atlas` images inherit `/bin/bash` as their entrypoint.
Harbor's default `sh -c "sleep infinity"` command then makes Bash interpret
the `sh` executable as a script, failing with exit 126 before agent setup.
The shared Docker startup hook clears that inherited entrypoint for this image
repository. Its overlay precedes task and caller Compose overrides, so their
explicit startup settings retain precedence. It handles tagged and digest
image references, including registry tasks and local replays.

On 2026-10-13 one sample had 16 exit-126 errors and four startup timeouts; the
next sample had 20 exit-126 errors. The entrypoint fix addresses exit 126.
Investigate image pulls or startup timing separately if timeouts recur.

## Docker registry failures

A reachable registry endpoint does not prove that all task images are
available. Inspect the failing trial's `exception_info` and Docker build
output. For example, on 2026-09-15 the configured mirror returned HTTP 403
and `docker.io/swerebench/* is forbidden`, preventing 19 of 20 sampled
SWE-rebench task environments from building.

For a namespace denial:

1. Confirm the selected task's base image and failing registry hostname.
2. Arrange an allowed registry route or pre-populate those exact images in
   the runner's Docker cache from an authorized source.
3. Verify a representative task environment builds on each runner before
   launching the full suite again.

Repeating the same forbidden pull or using `HARBOR_FORCE_BUILD=1` cannot fix a
Dockerfile whose `FROM` image is itself denied. Changing the shared Docker
daemon affects other runners on the host; coordinate any daemon restart.
Keep the sampled task list and failure report so unavailable dependencies
remain visible.

## Checkout and artifact recovery

Manual random-nightly dispatches can set `benchmark` to a catalog entry and
`tasks` to 1–20 exact task names to replay a failing sample. Empty task input
samples up to 20 CPU-compatible tasks from the selected benchmark; empty
benchmark input retains random selection. Explicit tasks require an explicit
benchmark. Selection validates task membership before launching Harbor.

The optional `revision` input selects the checkout, including upstream PR refs
such as `refs/pull/227/head`, while the workflow uses upstream's
`self-hosted-env` credentials. Dispatch only trusted revisions. Empty revision
uses the workflow commit. The workflow preserves its task selector before
checking out the requested revision so older revisions can use the replay
inputs too.

Both workflows repair run artifact ownership before checkout and after
cleanup, before artifact staging. Runner users need noninteractive sudo
access to `chown` for root-owned Docker artifacts. Recovery operates on the
run directory without traversing symlinks or expanding group/world access.

Rerunning an old workflow run uses its original workflow revision. To test a
merged workflow fix, dispatch a new run on the updated branch. Use the E2E
manual canary first, then the full suite (`tasks=all`).
