# Pi review discovery and verification

The Pi review action looks for defects in the supplied diff. Discovery returns
candidate defects with optional `verification_context` source ranges. When
verification is enabled, a fresh, tool-free Pi invocation tries to refute each
candidate using exact base/head source, including requested unchanged callers.
The verifier reuses the frozen replay citation validator.
It can abstain when evidence is missing; matching citations do not prove the
model's causal reasoning is correct.

## PR triggers

The GitHub-hosted **Pi PR request** runs on `pull_request` with no token
permissions, checkout, or secrets. It follows normal fork approval and merge
conflict rules. Once it succeeds, the review and summary workflows run on
`workflow_run` using the default branch revision and the `code-review` containers.
The request title supplies a PR number hint because GitHub can omit fork PRs
from the run's associated PR list. The resolver checks the open PR, repository,
source branch and exact head SHA against GitHub. Neither workflow downloads
PR artifacts or checks out PR code. Summaries apply only to openings against
`main` and skip an existing Pi summary from the Actions bot.

CI disables Pi tools, extensions, skills and context files for both jobs.
Discovery sees up to 120,000 bytes of metadata and diff. Truncation marks
coverage partial. Changes that require searching unchanged callers may be
missed. The verifier can still request bounded source excerpts through the
trusted Python code.

## Run modes

`--verification-mode` accepts:

- `off`: existing discovery/publication behavior, without a verifier.
- `shadow`: publish discovery candidates and report verification counts without
  filtering them. This is the workflow default while accuracy is evaluated.
- `enforce`: publish only candidates with a confirmed, citation-validated verdict.
  Rejected candidates are withheld. Missing evidence, invalid citations, budget
  exhaustion, and verifier failures also withhold the candidate and mark review
  coverage partial. They are never counted as a clean review.

For automatic runs, set the repository/environment variable
`LLM_REVIEW_VERIFICATION` to select the mode (default `shadow`). Manual dispatch
has a `verification_mode` choice and defaults `publish_review` to false. This
runs the full discovery and verification path even if that revision already
has a review; it writes only an evaluation report. Set `publish_review` to true
to publish a manual review. Dispatch from the default branch. The workflow
does not exercise proposed automation changes until they land there.

Local evaluation uses the existing provider environment variables and a trusted
checkout containing the event's base Git objects:

```bash
python3 .github/scripts/pi_pr_review.py \
  --event-path /tmp/pr-event.json \
  --prompt-path .github/scripts/pi_review_prompt.md \
  --verification-mode enforce --no-tools --no-publish \
  --output /tmp/pi-review-evaluation.json
```

`GITHUB_REPOSITORY`, `GITHUB_WORKSPACE`, `GITHUB_TOKEN`, `LLM_REVIEW_BASE_URL`,
`LLM_REVIEW_MODEL`, and `LLM_REVIEW_API_KEY` retain their existing meanings.
Use secure environment values, never place credentials in event files.
The event must contain `pull_request.number`, `head.sha`, and `base.sha`.
The reviewer checks both revisions again before publishing. Verification mode
is included in the review identity so modes do not share duplicate markers.
`--no-publish` requires `--output`. Output paths must not exist and local reports
are created with mode 0600. CLI callers default to `off` for compatibility.
Omitting `--no-tools` enables local tool-assisted discovery. Use that mode only
with trusted inputs.

## Bounds and reports

Verification checks at most six deduplicated candidates, in severity order,
with three concurrent processes and 120 seconds per process (including format
repair). Candidates beyond the limit remain visible as skipped. Source is
fetched once per revision into disposable Git stores; no PR code is executed.
Each candidate receives base/head excerpts around its anchor plus discovery's
caller/guard/test ranges, up to 20 excerpts of 200 lines and 100 KB total.
Renames include both paths. Changed line numbers may differ across revisions;
discovery should request the correct ranges explicitly. Truncated context must
lead to abstention when the omitted code is needed to decide the claim.
The model receives absolute line numbers on each excerpt line; citation quotes
must omit that added prefix and still match the original source exactly. The
numbered input counts toward the same 100 KB budget.

Workflow timeout increases from 20 to 30 minutes to accommodate the additional
pass. Shadow and enforce add up to six model invocations, with one bounded JSON
repair each, plus base/head source preparation. Review provider and model
configuration are unchanged.

Reports include revisions, discovery prompt/reviewer hashes, model, elapsed
time, coverage, failed lenses, tool counts, original candidate records,
verification verdicts, source metadata, citations, and findings selected for
publication. Status `failed` or `skipped` is distinct from a rejected candidate.
Failed verifier records include `failed_stage` (`source` or `verifier`),
`error_type`, and a fixed `error_category`. Invalid JSON/response framing uses
`response_format`; invalid verdict fields use `schema` with a `validation_code`
such as `invalid_rationale` or `invalid_citation_range`. These describe the final
failure after the existing repair attempt, without retaining its raw response.
Citation validation retains `validation_errors` and adds `citation_diagnostics`
with a zero-based `citation_index`, `source_id`, and code: `unknown_source`,
`false_absence`, `source_unavailable`, `range_outside_excerpt`, or `quote_mismatch`.
Mismatched citations are never relocated or accepted by approximate matching.
Full source excerpts and raw provider errors are omitted. Credential values are
redacted from free-text fields. Reports still contain source citations and
review text; GitHub artifacts inherit the repository's access controls and are
retained for three days. Stale/duplicate runs record their result without claiming
that a review completed. Review-level failures exit nonzero; partial reviews
remain completed runs with explicit coverage and verification counts.

## Measuring accuracy and cross-file recall

Compare Pi and Codex on the same frozen PR heads and base revisions. Independently
label each distinct root cause as a real introduced bug, false positive, or
unresolved; include unchanged callers and fixed revisions. Keep every revision
of the same PR/root cause in one evaluation partition. Measure precision,
confirmed-bug retention, cross-file bug recall against labeled bugs, abstentions,
failures, and latency. Count a duplicate root cause once. Comment counts alone
are not a quality score, and verifier agreement is not ground truth.

Use no-publish reports and the [frozen replay](pi_review_replay.md) for adjudication.
Only enable enforcement after reviewing false rejections and insufficient-
evidence cases: a bounded tool-free verifier can suppress real cross-file bugs
if discovery did not supply the relevant caller or base ranges. This implementation
has no measured claim of parity with managed Codex review.
