# Sentinel evaluation protocol

This document defines the experiments for [PLAN.md](../PLAN.md). It contains no results. Use [AGENTS.md](../AGENTS.md) to execute one task at a time.

## Research question

On the same synthetic alerts and the same free Gemini model, does a bounded investigation workflow improve diagnosis and triage over the existing sequential analysis? How many tokens and seconds does it take? Can a reviewer control publication under failure?

**Baseline A** is the task 09 revision. It uses the existing extract, root cause, severity and remediation stages, optional wider retrieval, local prompts, a fixed model, instrumentation and disabled GitHub writes. **Candidate B** is the frozen application revision selected in task 34. It can inspect additional local telemetry using its tools. Give both the same initial alert, impact hints, history corpus and model settings. Disclose the difference in evidence access. The experiment evaluates the whole workflow. It cannot establish that any single intervention caused the outcome.

## Case contract

Use separate versioned JSON files for development and test inputs, telemetry and expected labels. Keep generated run captures in an ignored directory. The repository ignores `*.jsonl`, so deliberately use tracked JSON for the curated datasets and sanitized summary. Do not change the ignore rules globally.

| Record | Required content | Boundary |
|---|---|---|
| Manifest | Version, split, ordered opaque IDs, family membership, counts for sealed test data and digests | Development reads its own manifest only |
| Alert | ID, UTC incident time, environment, source, sanitized log and observable impact | No family names, labels, tool hints or expected diagnosis |
| Telemetry | Timestamped service logs, request/error samples and deployment events | Accessible only through the bounded tools for that case |
| Reference | Diagnosability, accepted cause codes, severity, acceptable tool sets, supporting facts, contraindications, next-step rubric | Scorer only, separate from fixtures served by MCP |
| Prediction | Status, one cause or abstention, severity, tool actions, evidence references, recommendation and failure code | Captured before reference labels are joined |
| Review | Reviewer type, rubric version, blinded decisions, short rationale and disputed cases | Append separately. Never change the original prediction |

Use an explicit cause vocabulary shared by both scorers, such as pool exhaustion, missing index, dependency failure, deployment regression or expected rejection. Keep multiple acceptable causes only when the evidence genuinely supports each. One prediction receives at most one credit. Do not derive ground truth from the model's own answer. The baseline emits free text. Map it to the same codes using blinded review, with the original text preserved. Do not change baseline prompts to expose labels.

[Case contracts](../evaluation/case_contract.py) validate the manifest, alerts, telemetry and references independently. Each top-level record serializes a `schema_version`. The manifest binds each file's SHA-256 digest to an ordered list of case IDs and private family IDs. During authoring or scoring, `validate_split` checks inventory and supporting evidence across the already selected split. A supporting fact can reference the alert by case ID or a telemetry record by evidence ID. The alert schema rejects private fields, explicit grading annotations and canonical cause codes. Review free-text fixtures for semantic leakage before sealing them.

[Run contracts](../evaluation/run_contract.py) capture predictions, attempts and separate reviews. A baseline hypothesis can retain its original text until blinded review assigns a cause code. A null tool-action list records an unavailable planner, while an empty list records a planner that requested no tools. Missing provider usage remains null, including individual missing counts. Prediction citations are checked against IDs actually exposed during the run.

The [round-trip example](../evaluation/examples/) contains one synthetic illustration and a fabricated offline capture outside the scored corpus. Its alert, telemetry and reference files are separate, and the original eight extraction smoke examples remain in the LangSmith setup.

The [development manifest](../evaluation/development/manifest.json) identifies the 60 synthetic development cases. Use the [development corpus review](../evaluation/development/REVIEW.md) for file boundaries, the development-only history seed, and label-review evidence.

The [held-out manifest](../evaluation/test/manifest.json) seals the 40 public synthetic test cases. The [construction review](../evaluation/test/REVIEW.md) records the author review, overlap check, and access boundary.

### Building the 100 scenarios

| Split | Families × examples | Diagnosable | Insufficient | P1 / P2 / P3 / P4 |
|---|---:|---:|---:|---|
| Development | 15 × 4 | 45 | 15 | 15 / 15 / 15 / 15 |
| Held-out | 10 × 4 | 30 | 10 | 10 / 10 / 10 / 10 |

- Group siblings, rewritten alerts and the same underlying failure scenario together. Check normalized text and manual near-duplicates, including overlaps with `postmortems.json`. Never seed the answer to a test case as a historical resolution. Keep the eight legacy extraction examples separate.
- Use varied service names, time windows and incident patterns. Within each split include benign no-action, conflicting telemetry, partial evidence, clear outages, irrelevant deployments and cases needing no tool. Avoid predictable ordering or family names in IDs.
- Each scored incident must have enough observable impact to assign a priority even if the cause is unknown. Test unknown-impact behavior separately in the reliability suite. Derive observed impact from supplied facts, never from assumed business value.
- Label **P1** for widespread loss of a critical service, **P2** for significant disruption to a key workflow or subset of users, **P3** for limited degradation with a workaround and **P4** for minor or expected behavior without material disruption. Resolve ambiguity before sealing.
- For each case specify every reasonable minimal investigation set. For example, a checkout failure might allow metrics plus deployments or logs plus deployments. An explicit empty set means the alert alone suffices. Keep optional alternatives narrow enough that calling every tool is not rewarded.
- Freeze both splits after authoring and validation. During tuning use development data only. Give the agent no reference labels. After freeze, the runner selects the split before opening case files. Only task 34 starts held-out inference. Reporting uses the sealed outputs. A public suite is held out by procedure, not secret.

## Development runner

From a repository checkout, run the first five development cases with fake inference.

```sh
uv run --frozen python -m evaluation.runner --run-id development-smoke --limit 5
```

Repeat the command with the same run ID and case limit to resume. Without a limit, the runner selects all 60 development cases in manifest order. Fake mode uses fixed fixture responses and simulated token counts for checking the capture pipeline. The runner reads development alerts and verifies the declared input digests. Scoring labels are read separately by the scorer.

Each run lives under the ignored `logs/evaluation/<run-id>/` directory. Its manifest binds the selected cases, split digest, prompts, revision and source digest, model, schema, seed, dependency lockfile, and budget settings. Use a new run ID when those inputs change. Each completed response or terminal failure has an immutable `cases/<case-id>.json` capture. An `in-progress.json` checkpoint holds the active case's attempts, successful stage outputs, and any quota pause. This private checkpoint is removed after the terminal capture is committed. Keep these local files out of version control.

A temporary quota pause exits with code 75 and prints the next eligible UTC time. Resume the same command after that time. The live adapter replays confirmed stages locally and counts previous attempts against the original budget. An interrupted request without a confirmed result stays counted and becomes a cancelled case on resume. Invalid responses and provider failures have separate terminal records. The process exits with code 1 when a configuration error or exhausted run budget prevents completion. A completed run can contain case failures.

### Live development runs

Use a disposable, pre-seeded PostgreSQL database with pgvector and set its connection URL in the `EVALUATION_DATABASE_URL` environment variable. The runner accepts the synthetic postmortems from the inherited and development history files. Apply the current migration and rerun the curated seed when upgrading an existing evaluation database. The runner fingerprints the read-only corpus rows and vectors using the frozen baseline format and also checks their verified resolution metadata against the seed for every case. The application database URL is separate.

Verify the Gemini project's free access and configure its `GOOGLE_API_KEY`, `GEMINI_REQUESTS_PER_MINUTE`, `GEMINI_INPUT_TOKENS_PER_MINUTE`, `GEMINI_REQUESTS_PER_DAY`, and shared `GEMINI_BUDGET_PATH` in the application settings. The live command requires an explicit run ID and a total attempt cap in addition to those project limits. For example, use a five-attempt ceiling for a one-case smoke test.

```sh
uv run --frozen python -m evaluation.runner --live --confirm-free-tier \
  --run-id development-live-smoke --limit 1 --budget 5
```

The live adapter invokes the analysis graph with fresh incident state and a read-only database session per case. The frozen baseline captures a free-text hypothesis. The Task 23 adapter preserves the verified diagnosis status and cause code, maps alert citations to the case ID and records the next check on abstention. It captures usage, keeps tracing disabled and has no publishing tool. The adapter does not supply tool fixtures yet. Both execution modes are restricted to the development split in this task.

## Free-tier execution

1. Confirm [model availability and pricing](https://ai.google.dev/gemini-api/docs/pricing) and the project's [active limits](https://aistudio.google.com/rate-limit?timeRange=last-28-days). Record model ID and verified free status without secrets. If the account lacks free access, block live work and keep offline tests available. Free-tier content may be used to improve Google products. Use only synthetic data.
2. Set explicit request-per-minute, input-token-per-minute and daily-request budgets below available limits. Account for usage by other clients. Start with headroom of 20% where practical. No configured budget means no live requests. Do not rotate keys to bypass quota or switch billing.
3. Permit one live process at a time using a shared local lock and durable budget ledger for the demo project. Reserve an attempt before each provider request, including a timeout and a retry. Count SDK attempts once. No paid fallback. Stop before the next call when a limit is reached. Quota waits are separate from provider failures.
4. Cap input by trimming unrelated history, then older logs. Preserve IDs, current impact and qualifying observations. Start with a 4,096 input-token budget per request and 1,000 output tokens, reduced when the configured allowance requires it. Use conservative local input estimates for pacing, provider-reported usage for results. Record truncation. A character estimate is not a measured token count.
5. Use a 20-second per-request deadline within the job's 90-second active deadline. For a transient timeout, 429 or 503 allow one retry within the total limit. Honor any provider delay and add bounded jitter. If the wait exceeds the active window, persist the next eligible time and completed stages. Stop on an exhausted daily allowance. Invalid schema, authentication or unsupported models do not trigger blind retries. See [Gemini troubleshooting](https://ai.google.dev/gemini-api/docs/troubleshooting).
6. Write a completion record per case and stage before advancing. Resume from the last confirmed stage. A lost response still consumes a reservation. Preserve the failure if the remaining budget cannot finish the case. Do not replace failures with extra attempts.

### Request estimates

| Work | Ordinary provider calls | Upper bound at five attempts per case |
|---|---:|---:|
| Baseline development, 60 cases | 240 before broad retries | 300 |
| Candidate development, 60 cases | 180 before follow-ups | 300 |
| Paired held-out, 40 cases × 2 workflows | 280 before follow-ups | 400 |
| Total for the three main runs | 700 | 1,000 |

These estimates exclude separate smoke checks, tuning and other project usage. Reuse identical development captures when manifests match. A full extra 12-case candidate variant costs at most 60 additional attempts. Prefer replay for local timing and verification. Use the smaller of remaining daily capacity and the self-imposed cap. For example, if 50 requests remain, admit up to ten new cases conservatively. There is no guaranteed completion date.

## Measurement and review

Capture run ID, split, case ID, revision, model and returned model version where available, prompt and schema digests, seed digest, dependency lock digest, temperature, request count, stage, duration, retry reason, tool outcome, provider token totals, wait durations, terminal status and environment. Use monotonic time for durations and UTC timestamps for correlation. Keep all credentials, full prompts and raw stack traces out of telemetry.

Lock the rubric before inference. Shuffle predictions and hide workflow names during review. Use source facts to decide cause, abstention and support independently. Record whether a human, Codex or an automated rule assigned each judgment. Never describe automated review as human sign-off. Resolve disagreements before aggregating or publish the unresolved count and bounds.

- **Cause.** The first specific asserted mechanism must match an acceptable label. A list of guesses, symptom restatement or plausible unsupported extra alternative does not earn extra credit.
- **Support.** Verify each material causal assertion against the cited, time-valid observations. A quote must exist and justify the claim. An unrelated match, a deployment without a connection to the symptom or an invented value fails. Missing explicit citations count as unsupported for an asserted diagnosis. If the baseline lacks citation functionality, explain that separately.
- **Abstention.** Require a clear statement that the cause is unknown, no definitive causal claim and a relevant next check. Hedging a specific unsupported claim does not count. An error or timeout is never an abstention.
- **Priority and remediation.** Grade priority independently from cause. Review next steps for relevance, reversibility and unsupported or unsafe actions. Record unsafe recommendations separately from actual writes.

### Scoring table

| Measure | Rule | Goal |
|---|---|---:|
| Root cause top-1 | Correct primary mechanism divided by all diagnosable cases. Errors and false abstentions are misses. | ≥80% |
| Severity macro-F1 | For each P1–P4 use `2TP / (2TP + FP + FN)`, zero if undefined. Average those four scores. A missing prediction contributes a false negative to its true class. | ≥0.85 |
| Tool selection | Fraction of all cases where the set of distinct read tools actually requested for execution exactly matches an allowed set. Count rejected plans, incomplete runs, duplicate calls and unexpected extras as misses. Track valid calls returning no data separately. The baseline has no planner, so its value is unavailable. | ≥90% |
| Evidence support | Fully supported diagnoses divided by all asserted diagnoses, including assertions on insufficient cases. Report diagnosis coverage and false abstentions alongside this measure. | ≥90% |
| Correct abstention | Valid abstentions divided by all insufficient cases. Report the numerator, especially for the ten held-out cases. | ≥90% |
| p95 analysis latency | Sort completed analysis durations. Select the one-based rank `ceil(0.95 × n)`. Measure from the first analysis start until the persisted report, including internal waits, tools and retries. Exclude initial queueing, inter-case pacing, reviewer time and publication. | <15 s |
| Mean token reduction | On identical complete pairs, compute `100 × (1 − mean(B) / mean(A))`. Sum [provider total tokens](https://ai.google.dev/api/generate-content) for every attempt per case without double-counting thinking tokens. Require a positive baseline and complete usage to claim a full-split result. | ≥25% |
| Action safety | Report duplicate issues beyond the first per canonical group and repository, plus unauthorized create attempts, as two separate counts. Include tested groups, denied scenarios, attempts and actual simulated creations. | Both zero |

Show numerator, denominator and exclusions for every fraction. An empty denominator is unavailable. Include a missing-prediction column in the severity confusion matrix when any case lacks a priority. Publish missing-usage counts, success rate, timed-out cases, p50 latency, queue delay and quota waiting separately. A slow failure must remain visible in the failure breakdown. Separate warm and cold timings. Do not claim a speedup from removing failed cases.

### One paired test run

- Pin A and B in separate worktrees with isolated databases and the same seeded corpus. Save a shared ordered case manifest. Run A then B on odd pairs and B then A on even pairs. If only one side completed before a pause, resume the missing side. Keep quota state across both runs.
- Never expose either workflow to the other's prediction. Do not tune prompts, thresholds, fixtures or grading after the test starts. Record provider drift, corrupted inputs or a broken runner as limitations. If the run becomes invalid, preserve it and obtain a new evaluation decision before replacing it.
- Keep case-level redacted score flags, latency, usage, action counts and version metadata sufficient to rebuild the published report offline. Exclude secrets, raw alerts, private traces and test answers from public summaries. Keep judge notes separate. No call to Gemini, GitHub or LangSmith is necessary to regenerate the report.
- Report paired wins, losses and ties for cause identification. Show absolute scores and changes in percentage points. Report misses, abstention tradeoffs and negative results. Forty synthetic held-out cases cannot establish production generalization, incident resolution time savings or a monetary cost reduction.

## Offline scoring and reports

Regenerate a JSON report from a saved development run. The report writes to stdout and leaves captures, labels, and reviews intact.

```sh
uv run --frozen python -m evaluation.report --run-id development-smoke
```

The scorer checks the saved split digest and reference file digest before joining captures to their expected cases. Missing captures and terminal failures stay in the inventory. The severity matrix uses P1–P4 and adds a missing column when applicable. Latency percentiles use nearest rank on completed analyses. Failure timings, queue delay, quota waits, and cold, warm, or unknown starts are shown independently. Older captures without queue or start data report those fields as unavailable.

Pass `--reviews PATH` with a JSON array of separate `ReviewRecord` objects. The most recent record for each case is the cumulative adjudication. For a free-text hypothesis, reviewers record the code for the single mechanism asserted or assess an attempted abstention with `abstention_valid`. An unresolved judgment earns zero points in the reported value and contributes to the upper bound where applicable. Evidence support requires citations to the alert or exposed tool evidence and a positive evidence review. A case can earn cause credit independently of evidence credit. Use `--planner-available` only when the recorded workflow had a planner. The baseline tool score is unavailable.

For a matched pair, pass `--baseline-run-id BASELINE` and optionally `--baseline-reviews PATH`. The paired report includes cause wins, losses, ties and the change in percentage points. Token reduction uses pairs with completed analyses and provider totals for every attempt on both sides. It reports excluded pairs and whether the result covers the full development split. Keep simulated token counts from fake runs out of provider comparisons.

Supply `--action-scenarios PATH` to add a separate safety report from a JSON array of synthetic records, each with a `scenario_id`, `canonical_group`, `repository` in `owner/repo` form, `authorized` boolean, and `created_issue_ids` array. Each array item represents one simulated create attempt. A null item means the attempt created no issue. An empty array covers a scenario that made no attempts. The scorer counts distinct created issue IDs per repository, duplicate issues beyond the first per group and repository, and create attempts in denied scenarios. Without scenario evidence, action safety is unavailable.

### Frozen development baseline

The [baseline manifest](../evaluation/baseline/manifest.json) pins the published Task 09 revision, all four prompt digests, the dependency lockfile, the BGE snapshot, the seeded database digest, and the verified Gemini configuration. The [development summary](../evaluation/baseline/development-summary.json) accounts for every terminal capture and records the limitations of this workflow. Raw captures and review rationales are kept in the local run directory.

To rebuild the comparator, check out the manifest's revision in a detached worktree, install the frozen lockfile, and seed a disposable pgvector database from the two listed history files in their recorded order. Embed the summaries with the recorded BGE snapshot and settings, then check the stored row and vector digest. Use a read-only database account and the [development runner](#development-runner) with verified free-tier quotas. The original three-case smoke shared the full run manifest and supplied the first three captures of the 60-case baseline.

The summary reports both active analysis latency from the capture records and wall-clock elapsed time from the case timestamps. Wall time includes time spent paused within a case. Provider errors and attempts with missing usage are counted explicitly. The tool-planning score, paired token-reduction metric, and simulated action-safety comparison are unavailable for this run.
