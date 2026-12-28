# Sentinel implementation plan

**Status — planning only.** No implementation task has started. Begin with 00 only when implementation is requested. The goals are a useful incident investigation demo, credible measurements and a small service that runs on one machine.

Read [AGENTS.md](AGENTS.md) for execution and Git rules and [docs/EVALUATION.md](docs/EVALUATION.md) for the scoring and quota protocol. All proposed files, commands and thresholds below describe future work. Existing code paths refer to [Sahilarora2165/Sentinal](https://github.com/Sahilarora2165/Sentinal) at `c347173`.

## Problem analysis

The current FastAPI service accepts a log and processes it in a second request. Four sequential Gemini stages parse fields, hypothesize a cause, assign P1–P4 and propose remediation. LangGraph may broaden retrieval once. A GitHub MCP node then attempts a write before database persistence. A successful write followed by a failed commit can cause a duplicate on retry. A failed write can discard the diagnosis.

The current graph treats any vector match as proof, leaves recurrence unset and counts the first attempt as a retry. The eight examples in `evaluation/langsmith/dataset_setup.py` score extraction alone. The local review observed 37 tests passing with a dummy LangSmith key and 49% statement coverage of `app`. Recheck this starting point. Neither figure measures diagnosis quality.

## Architecture and technology choices

Keep Python 3.11, FastAPI, Pydantic, LangGraph, SQLAlchemy, Alembic, PostgreSQL with pgvector, local BGE embeddings and MCP. One API process, one serial worker and one database suffice. Use a local read-only MCP subprocess for synthetic telemetry. Isolate the existing GitHub write tool from all model-selected calls.

1. Validate, redact and store a delivery. A second authenticated request queues analysis and returns a status URL.
2. Claim one job. Extract fields, group recurrences, retrieve related history and choose a bounded set of local tools.
3. Check evidence, rank one cause or abstain, classify impact and propose a safe next step. Persist the findings and any draft atomically.
4. A reviewer approves the exact draft or rejects it. The worker can publish an approved draft separately. A rejected, stale or ambiguous operation never silently retries a write.
5. Report decisions and timings without retaining raw sensitive inputs. Use the same analysis path for the benchmark with all external writes disabled.

**Gemini choice.** Start with `gemini-3.1-flash-lite` for both existing model roles. It already has an integration here and is listed on Google's [free tier][pricing] with [structured outputs][model]. Use one configurable model, local prompts and free local tools. Groq adds a second adapter and another quota to manage. Reconsider it only if measured development results or account availability justify it. Verify access and [active per-project limits][limits] before a live run. Never assume a fixed daily allowance or enable paid fallback. Use synthetic data only for hosted inference.

**Call budget.** Combine extraction and tool selection in call 1, diagnosis in call 2, severity and remediation in call 3. Allow at most one follow-up investigation decision and one transient retry across the entire job. Maximum five provider attempts, including unsuccessful requests. Tool execution, verification and scoring require zero Gemini calls. Run only one live workload per project at a time.

## Implementation plan

| Phase | Tasks | Deliverable |
|---|---|---|
| [1. Safe baseline](#phase-1--safe-baseline) | 00–04 | Attribution, offline development, safe defaults and usage capture |
| [2. Evaluation](#phase-2--evaluation) | 05–10 | 100 cases, scoring and a frozen comparison workflow |
| [3. Backend](#phase-3--backend) | 11–14 | Authenticated ingestion and durable analysis |
| [4. Investigation tools](#phase-4--investigation-tools) | 15–19 | Three real MCP tools over local synthetic data |
| [5. Agent decisions](#phase-5--agent-decisions) | 20–25 | Recurrence, adaptive investigation and grounded findings |
| [6. Review and delivery](#phase-6--review-and-delivery) | 26–29 | History, human decisions and recoverable publication |
| [7. Verification and release](#phase-7--verification-and-release) | 30–36 | Reliability tests, free-tier measurements and reproducible demo |

### Coverage of the eight improvements

| Improvement | Primary tasks | Evidence to retain |
|---|---|---|
| 1. Autonomous investigation | 22, 25 | Tool choices, stop reasons and call counts |
| 2. MCP integration | 15–19 | Real stdio contract tests with deterministic fixtures |
| 3. Evidence-backed causes | 21, 23–24 | Cause accuracy, cited facts, abstentions and severity |
| 4. Human approval | 26–29 | Durable decisions and write attempts |
| 5. Deduplication | 12, 20–21, 28 | Concurrent replay, recurrence and false-merge tests |
| 6. Benchmark | 05–10, 34–35 | Matched baseline and candidate results |
| 7. Backend reliability and security | 01–02, 11–14, 26–30, 32–33 | Failure injection, migrations and CI |
| 8. Performance and observability | 03–04, 25, 31, 34–35 | Tokens per incident, p95 latency and quota waits |

### Metrics and acceptance policy

| Metric | Initial goal | Evaluation population |
|---|---:|---|
| Top-1 root cause accuracy | ≥80% | Diagnosable cases |
| Severity macro-F1 | ≥0.85 | P1–P4 across the whole split |
| Tool selection accuracy | ≥90% | Exact acceptable tool sets including no-tool cases |
| Evidence-supported diagnosis rate | ≥90% | All asserted diagnoses |
| Correct abstention rate | ≥90% | Cases with insufficient evidence |
| p95 analysis latency | <15 s | Completed analyses including internal waits |
| Mean token reduction | ≥25% | Same cases and model against the frozen baseline |
| Duplicate or unauthorized GitHub actions | 0 of each | Explicit failure and authorization tests |

The first seven are experimental goals. A missed goal requires honest reporting and analysis. Zero unsafe actions, preserved data, no unapproved live writes and a reproducible report are release requirements. See [metric definitions](docs/EVALUATION.md) for denominators and rejection rules.

### How to execute each task

The previous task is the prerequisite unless the user explicitly changes the order. Each checkbox is one bounded change and one publication checkpoint. The comparison in each task covers the relevant implementation choices for this stack. Linked sources explain the underlying mechanisms. Local thresholds are design decisions to test.

1. Inspect the named paths, reproduce the problem and implement only the specified change with tests.
2. Meet all acceptance criteria, apply the [shared checks](AGENTS.md), mark that task and inspect the staged diff.
3. Commit as `task-<id>: <imperative summary>`, push immediately to the verified feature branch and verify the remote SHA. Open the phase PR on the first task and update it on every subsequent task with a short summary and acceptance evidence. Use a separate PR for a standalone review item.
4. Check CI and report the result before advancing. Respect any single-task stop request. Resolve a blocked push or failed check before starting another task. The last task of a phase makes its PR ready for review. Merging is separate.

## Phase 1 — Safe baseline

### 00 — Preserve upstream attribution

- [x] **Task 00.** Restore the original MIT notice from [the source revision](https://github.com/arun-nivaas/Sentinel-incident-response/blob/ff8803964841a804d634ec7236626f8f989de5a5/LICENSE) in the portfolio branch. Add a short README provenance section separating the inherited workflow from subsequent work. Leave the original checkout's pending edits alone.
- **Decision.** The portfolio snapshot lacks the upstream notice. Preserve the original text verbatim. A repository link alone omits the notice and a fresh license would lose the original attribution.
- **Acceptance.** Compare the file byte for byte against `ff88039:LICENSE` in the source history. Verify the attribution link and ensure no unimplemented features or measurements are claimed. Only documentation changes in this task.

### 01 — Make local tests independent of external secrets

- [x] **Task 01.** Inspect `app/core/settings.py`, `tests/conftest.py`, `.env.test`, `.env.example` and CI. Align the LangSmith variable names, remove the database URL print, make remote settings conditional and avoid constructing live clients on import.
- **Decision.** Local fake settings and injected clients exercise real application wiring. Real CI secrets couple tests to accounts. Mocking the entire settings layer hides configuration mistakes. Keep validation at the boundary that enables each integration. See [OWASP logging][logging].
- **Acceptance.** In a clean checkout with no private environment or network, the existing suite collects and passes with installed dependencies. A missing key fails only when its live mode is selected. Capture a fresh coverage baseline with `uv run --frozen pytest --cov=app --cov-report=term-missing`. A sentinel credential never appears in captured output.

### 02 — Remove automatic writes and preserve error identity

- [ ] **Task 02.** In `incident_graph.py`, end analysis after remediation. In `incident_process_service.py` save analysis without an empty GitHub record. Fix the incorrect GitHub label in `root_cause_node.py`, distinguish attempts from retries, and preserve provider, tool and database errors across layers.
- **Decision.** A separate delivery step survives a GitHub outage. A database rollback cannot undo an external write. A prompt telling the model to be careful cannot enforce authorization. Keep the old retry condition behavior while correcting the counter. See [LangGraph side effects][approvals].
- **Acceptance.** Mocked graph tests show zero GitHub calls for P1, P4 and low-confidence inputs. The first pass reports zero retries, the broadened pass one, and no third attempt occurs. An injected retrieval error retains its category. A commit failure rolls back without a write.

### 03 — Pin a free model and local prompt templates

- [ ] **Task 03.** Adapt `app/llm/llm_provider.py`, `app/core/prompt_registry.py`, `app/prompt_library/prompts.py` and `script/push_prompt.py`. Build versioned templates locally from the current system and human messages. Route both roles through one configured Gemini ID and cache the client per process. Make LangSmith tracing and publishing opt-in.
- **Decision.** [Native structured output][schema] plus local Pydantic validation avoids a repair call for malformed prose. Local templates prevent an unpinned Hub change or a new per-request client from invalidating comparisons. Preserve the original four logical stages through task 10.
- **Acceptance.** Both roles resolve to the specified ID. Tests render all four prompts including retrieved context and recurrence. No prompt pull, push or trace occurs by default. A bad response fails validation with a typed error. An explicitly enabled live check uses at most one synthetic request after verifying free access.

### 04 — Bound and measure every Gemini request

- [ ] **Task 04.** Add a shared invocation boundary under `app/llm/`. Replace raw payload logging in `app/utils/response_log.py` and all four agents with the event fields in [the protocol](docs/EVALUATION.md). Add a serial request limiter, deadlines, attempt counter and daily budget. Include parsing failures in telemetry.
- **Decision.** Capture [provider usage][tokens] from the raw response alongside the parsed schema. Character estimates vary by input. Layered SDK and graph retries can multiply calls. Keep a single retry owner and use [provider backoff guidance][errors].
- **Acceptance.** A fake clock proves a sixth attempt is impossible, quota exhaustion pauses new work, a transient error gets at most one retry and invalid requests never retry. SDK retries are disabled or accounted for. No missing usage becomes zero. Logs contain IDs and durations with no prompt, response, raw log, token secret or stack content.

## Phase 2 — Evaluation

### 05 — Define a case and scoring contract

- [ ] **Task 05.** Under `evaluation/` define separately validated incident inputs, telemetry, expected answers and run records. Follow [the case contract](docs/EVALUATION.md). Keep the existing eight extraction examples as smoke tests outside the 100.
- **Decision.** Curated cases with categorical labels and acceptable alternatives permit deterministic evaluation. Substring matching rewards keyword dumps. A second LLM judge adds quota cost and inconsistent labels. Reserve blinded review for semantic questions. See [evaluation design][eval].
- **Acceptance.** Tests reject duplicate IDs, unsupported priorities, unknown tools, missing evidence references, an abstention with a claimed cause and an expected label embedded in model input. An example round-trip preserves nulls, UTC timestamps and version fields.

### 06 — Assemble 60 development scenarios

- [ ] **Task 06.** Create 15 independent failure families with four synthetic incidents each. Use small reviewed JSON fixtures, shared telemetry builders if needed and explicit case IDs. Include incident time, service, environment and impact. Provide unrelated telemetry and misleading historical matches.
- **Decision.** A small balanced suite is inspectable on a free quota. Copying postmortems into alerts leaks answers. Random variations of one template overstate generalization. Group by causal mechanism and scenario lineage using [grouped split principles][split].
- **Acceptance.** Validate 60 unique cases, 45 diagnosable and 15 insufficient, with 15 per severity. Cover all three tools, multi-tool and no-tool cases, benign outcomes and missing telemetry. Independently review label consistency and record who or what reviewed it. No held-out files are needed to run development.

### 07 — Freeze 40 independent test cases

- [ ] **Task 07.** Author ten additional families following the same rubric. Check overlap against the 60 development cases and the seed corpus before sealing. Store inputs and labels separately from development and publish a versioned manifest with counts and file digests.
- **Decision.** A sealed, family-separated test set catches template memorization. A random row split can put siblings on both sides. A fixed small split avoids the cost of repeated live cross-validation. See [group separation][split].
- **Acceptance.** At construction time validate 40 cases, 30 diagnosable and ten insufficient, ten per severity and zero family or near-copy overlap. After sealing, a development run succeeds with all test paths inaccessible. Ordinary CI never decodes them. Document whether the cases are public, synthetic and author-reviewed.

### 08 — Implement a resumable runner

- [ ] **Task 08.** Add an offline-first runner and capture format under `evaluation/`. Default to development and fake inference. Require explicit live mode, a budget and a run ID. Write each completed case atomically in a local run directory. Use one isolated input and clean incident state per case.
- **Decision.** Local append-only results survive quota interruptions and avoid dependency on LangSmith datasets. An in-memory batch loses work. Automatic reruns after ambiguous API responses can duplicate usage. See [Gemini limits][limits] and [retry guidance][errors].
- **Acceptance.** Interrupt a five-case fake run after two completions. Resume only the remaining three, preserving prior outputs and usage. Reject changed case, prompt, code or model manifests. Demonstrate that malformed results, provider errors and quota pauses are distinct. No GitHub tool is reachable.

### 09 — Implement the eight metric calculations

- [ ] **Task 09.** Add an offline scorer and report generator under `evaluation/`. Implement all formulas in [the scoring table](docs/EVALUATION.md), a per-case decision record, a four-class confusion matrix, and a separate action-safety report. Fix the extraction evaluator so schema validity actually validates the output.
- **Decision.** Fixed-label [macro-F1][f1] keeps each severity visible. Overall accuracy can hide rare urgent errors. Separate evidence support from correctness and separate missing data from zero. Preserve the original capture when applying review decisions.
- **Acceptance.** Hand-calculated tests cover a wrong priority, abstention on an answerable input, a correct but unsupported cause, an extra tool, missing usage, ties in p95 and zero denominators. A failed run cannot improve the score by disappearing. Regeneration is deterministic with no provider calls.

### 10 — Capture and freeze the baseline

- [ ] **Task 10.** Freeze the four-stage workflow at the task 09 commit with task 02's write protection, task 03's common model and task 04's counters. Record the exact SHA, templates, dependency lock, database seed and configuration. Run a three-case development smoke, then a resumable 60-case baseline within quota. Reuse matching smoke captures.
- **Decision.** A pinned worktree preserves this comparator while the main code changes. A second permanent production graph creates maintenance overhead. This compares two complete workflows under the same model. It cannot isolate the effect of one tool. See [matched evaluation guidance][eval].
- **Acceptance.** Rebuild the baseline from its published revision. Account for all 60 development cases, including failures. Publish only sanitized aggregate results and the manifest. Mark unsupported capabilities unavailable. No test-set inference, live issue call or reference label in a prompt. If quota runs out, resume the same run at the next available window.

## Phase 3 — Backend

### 11 — Protect the API and redact incident data

- [ ] **Task 11.** Add FastAPI header-key dependencies for submitter and reviewer roles to `app/api/v1/incident_router.py`. Require distinct server-configured secrets, deny missing or wrong roles and bind the demo locally. Limit streamed request bodies to 64 KiB, validate nonblank payloads and bounded source names, disable wildcard credentialed CORS and apply a modest single-process per-key rate limit. Scrub credential patterns and personal identifiers before storage and inference.
- **Decision.** Two [header keys][auth] suit a single-team demo. A shared key cannot enforce reviewer separation. Full OAuth adds identity infrastructure. Do not claim user-level audit identity. Avoid trusting a client-provided source string. Use [REST guidance][rest] and [log minimization][logging].
- **Acceptance.** Test missing and invalid keys, wrong role, valid calls, blank and oversized chunked bodies, 429 and successful cooldown. Canary credentials and emails are absent from stored input, model requests, errors and logs. Health checks reveal no secrets. Document that broader exposure requires TLS and stronger identity controls.

### 12 — Separate delivery replay from incident recurrence

- [ ] **Task 12.** Replace `find_by_payload` in `incident_repository.py` with a unique source plus delivery key. Accept `Idempotency-Key` for retries. If omitted, give each request a fresh ID and return it. Store a normalized sanitized payload digest to detect conflicting key reuse. Add a reviewed Alembic migration and a foreign key plus uniqueness on `parsed_incidents.raw_incident_id`.
- **Decision.** [PostgreSQL conflict handling][keys] coordinates concurrent workers. A check-then-insert races. Global body equality swallows legitimate repeats. Delivery keys identify transport retries, while task 20 groups distinct incidents. Manually inspect [generated migrations][migrations].
- **Acceptance.** Against real PostgreSQL, ten concurrent identical deliveries produce one record and the same ID. A conflicting body returns 409. Another source or new key creates a new record. Upgrade a populated fixture without losing rows. Pre-existing duplicate or orphaned parsed rows stop migration with a diagnostic instead of silent deletion.

### 13 — Persist the analysis queue

- [ ] **Task 13.** Extend raw incident status with `pending → queued → running → completed` and `failed`. Map previous `processed` rows to completed. Store availability time, claim identifier, lease expiry, attempt count, request budget used and sanitized failure code. Change `POST /api/v1/incident/{id}/process` to atomically queue work and return 202 with a polling URL. Provide a minimal authenticated status GET now.
- **Decision.** A database row reuses existing infrastructure. [FastAPI background tasks][background] lack a durable job record. Celery and Redis add services before the load warrants them. A short [row-lock transaction][jobs] handles simultaneous requests.
- **Acceptance.** A migration test preserves old results. Concurrent processing requests produce one queued job and no model calls in the API. Polling returns the correct state. Unknown ID returns 404. A completed replay returns the existing result reference. Document the changed synchronous response contract.

### 14 — Run and recover a serial worker

- [ ] **Task 14.** Add one worker entry point under `app/`. Claim the oldest eligible row with `FOR UPDATE SKIP LOCKED`, commit the lease, run analysis outside the claim transaction and conditionally finalize using the claim ID. Use short independent database sessions for retrieval and saves. Persist budget reservations before live attempts. Add an authenticated retry for recoverable failures.
- **Decision.** Use one serial consumer with a 120-second lease, a 90-second active execution deadline and at most one recovery claim. Defer longer quota waits with a next-eligible timestamp. Track deferrals separately from failures. An open database transaction across inference ties up connections. See [queue locking][jobs] and [SQLAlchemy session isolation][db].
- **Acceptance.** Two competing workers cannot finalize the same job. Kill the owner, advance the clock and verify lease recovery. A stale owner cannot overwrite results. A crash never resets the five-call limit. A quota pause preserves progress or stops at the budget. A permanent error cannot loop. Injected save failure leaves no partial findings.

## Phase 4 — Investigation tools

### 15 — Validate investigation tool responses

- [ ] **Task 15.** Define Pydantic contracts in a shared module for `search_logs`, `get_service_metrics` and `list_deployments`. Bind the fixture, service, environment and incident timestamp server-side. Return tool name, status, stable evidence ID, timestamp, value or excerpt, source and truncation flag. Accept only a fixed lookback and bounded result limit.
- **Decision.** [MCP output schemas][tools] make clients testable. Free-form text loses provenance. Arbitrary paths, database queries and URLs give an untrusted planner unnecessary authority. Distinguish `ok`, `empty`, `unavailable` and `invalid`.
- **Acceptance.** Reject extra fields, unsupported tools, arbitrary paths, future events, mismatched service and malformed timestamps. Replayed observations keep identical IDs. The model cannot override fixture boundaries. Empty and failed results remain distinguishable.

### 16 — Search relevant logs

- [ ] **Task 16.** Implement the first read-only handler under `mcp_servers/investigation/`. Filter synthetic records to the incident service and environment in the preceding 15 minutes, ending at incident time. Rank by normalized error and matching stack frame, then recency and stable ID. Return up to five redacted excerpts of at most 240 characters.
- **Decision.** In-memory filtering over tiny fixtures is deterministic and debuggable. A search cluster, embeddings or a second prompt increase cost for exact error tokens. Treat text as untrusted [data][injection].
- **Acceptance.** Fixed tests cover tied rankings, repeated lines, wrong service, time boundaries, no hits, credential redaction and embedded instructions. Repeated calls are identical and make no network or model requests.

### 17 — Query service impact

- [ ] **Task 17.** Implement `get_service_metrics` over local timestamped request, error and latency samples. Compare the last five minutes with the preceding ten. Return request totals, error fractions, p95 from raw durations and observed sample counts for both windows.
- **Decision.** Count-weighted rates and raw-sample percentiles preserve traffic differences. Averaging precomputed percentiles is misleading. A local fixture adapter avoids running a monitoring cluster. Follow the [same percentile convention](docs/EVALUATION.md) used by the report.
- **Acceptance.** Hand-check a traffic spike, unequal request volumes, a zero denominator, missing samples and a late sample. Zero traffic yields unknown error rate. No future data are included. Every reported window has an evidence ID and units.

### 18 — Find recent deployments

- [ ] **Task 18.** Implement `list_deployments` over the preceding 60 minutes, returning at most three matching events with version, state, time and sanitized change summary. Tie-break on immutable event ID.
- **Decision.** Deployment history provides a time correlation at no API cost. A live GitHub integration would require more credentials and nondeterministic fixtures. A recent release alone cannot establish a cause. See [tool result validation][tools].
- **Acceptance.** Include a failed rollout, a rollback, an unrelated service, a future deployment and no deployment. Check ordering, inclusive time bounds, redaction and empty output. No handler emits a diagnosis or expected case label.

### 19 — Connect the local MCP server

- [ ] **Task 19.** Register exactly the three handlers with FastMCP. Use one stdio session per investigation in `app/mcp_client/`, explicit environment allowlisting, structured result validation and a two-second per-tool deadline. Keep protocol output on stdout and diagnostics on stderr.
- **Decision.** [Stdio][stdio] matches the existing project and needs no listening port. Per-call processes add launch time. A long-lived server complicates case isolation. Keep the GitHub tool in a separate process and exclude all credentials from the read server.
- **Acceptance.** Start a real subprocess, discover exactly three read tools and call each end to end. Force a malformed result, MCP error, timeout and early exit. Return a typed unavailable status and clean up the child process. No GitHub operation is discoverable and no API key is inherited.

## Phase 5 — Agent decisions

### 20 — Group recurring incidents

- [ ] **Task 20.** Update `app/utils/fingerprint.py` and the processing repository. Normalize service, environment, error, route parameters and top application frame. Preserve meaningful versions and literal route segments. Do not group without service, error and a distinguishing route or frame. Group distinct deliveries within a rolling 30-minute window, retaining one canonical incident and a prior-occurrence count.
- **Decision.** A normalized exact fingerprint plus a serialized database update is cheap and explainable. Raw equality misses changing request IDs. Semantic clustering can merge unrelated outages. Use a unique grouping row per fingerprint with a locked last-seen update and durable membership per delivery. See [atomic upsert][keys].
- **Acceptance.** Two concurrent equivalent incidents share a canonical ID. Counts progress from zero to one prior occurrence. Reprocessing the same delivery does not increment them. Changed environment, different frame, unknown fields and an expired window do not merge. A later high-impact occurrence still receives fresh severity analysis.

### 21 — Supply historical evidence and verified resolutions

- [ ] **Task 21.** Extend `retrieval_service.py` and `root_cause_agent.py` to return stable postmortem IDs, redacted summaries and distances. Keep local BGE and top two exact cosine results. Start with the existing strict 0.35 distance limit. Include matching prior resolutions only from curated postmortems or explicitly verified records. Pass actual recurrence, including zero.
- **Decision.** [Exact pgvector search][vector] is appropriate for the 15 seed documents. Approximate indexing and reranking complicate this small corpus. Keep analogy separate from current observations. A suggested fix or closed issue is insufficient evidence of resolution.
- **Acceptance.** Seed twice without duplication. Validate the 768-dimensional embedding contract. Test a known match, an unrelated match, absence, a zero recurrence and a repeated incident. A historical match cannot independently set `rag_grounded` or confirm a current cause. Keep broad retrieval disabled unless a development experiment justifies it.

### 22 — Add a bounded investigation planner

- [ ] **Task 22.** Extend the log extraction schema to produce a short investigation objective and an ordered list of zero to two allowed tool names. Resolve arguments from validated incident context. Add conditional routes in `incident_graph.py` and explicit typed state fields. Record requested, rejected and executed tools separately.
- **Decision.** [Structured routing][flow] lets Gemini choose relevant evidence while app code enforces limits. Always calling every tool obscures tool selection. An unrestricted reasoning loop risks quota exhaustion. Use short decision codes such as `impact_unknown` rather than storing private reasoning.
- **Acceptance.** Stubbed outputs exercise no tools, one tool and two tools. Reject extra tools, duplicated names, unknown arguments and attempts to invoke GitHub before execution. Store the actual route and evidence IDs. This initial step makes one model request.

### 23 — Verify evidence and allow abstention

- [ ] **Task 23.** Change `RootCauseSchema`, agent, mapper and state to return `diagnosed` or `insufficient_evidence`, one cause code when supported, a hypothesis, evidence IDs and matching short excerpts or typed numeric observations. Generate an actionable next check when evidence is insufficient.
- **Decision.** [Schema validation][schema] checks shape. Application checks must resolve each cited observation to the same incident, verify text or numeric equality and require current evidence. Confidence and retrieval distance alone cannot verify meaning. Measure semantic support independently through [the review rubric](docs/EVALUATION.md).
- **Acceptance.** Valid current evidence passes. Missing IDs, forged excerpts, inverted numeric values, past incidents alone and unresolved contradictions trigger abstention or the single allowed follow-up. An abstention has no definitive fix. Persist checks and expose them via the mapper. A valid quote with a wrong conclusion is still scored as unsupported.

### 24 — Classify impact and draft a safe next step

- [ ] **Task 24.** Combine the severity and remediation generation into one structured Gemini call while retaining separate persisted findings. Base P1–P4 on observed impact and service criticality. Preserve unknown impact explicitly. Produce a bounded recommendation, verification step and issue title/body fields rendered through a local template.
- **Decision.** A combined call removes one repeated context transmission. A deterministic policy enforces escalation for explicit widespread critical failure and blocks unsupported destructive instructions. A model estimate alone cannot establish business impact. See [structured responses][schema] and [approval controls][injection].
- **Acceptance.** Exercise core outage, partial degradation, isolated fault, benign validation and missing impact. A severe outage with unknown cause can still be escalated. Weak evidence triggers investigation guidance. Benign no-action results create no draft. No generated command runs and no model-selected repository is accepted.

### 25 — Integrate the bounded graph

- [ ] **Task 25.** Wire tasks 19–24 into the worker. On an empty or contradictory result allow one additional planner call for an unused read tool before final diagnosis. Stop after three distinct tool executions. Replace the old confidence-only retrieval loop. Persist compact stage outputs, call reservations and stop reasons so recovery can reuse completed work.
- **Decision.** A [conditional LangGraph edge][flow] supports a single adaptive follow-up. Trigger it deterministically on a missing requested observation, disagreeing measurements for the same window or a failed lookup, only when an unused tool and enough calls remain. Repeated broad searches add weak analogies. A full graph checkpoint service duplicates the job record for this short workflow. Never replay a completed external effect.
- **Acceptance.** End-to-end graph tests cover ordinary three-call analysis, four-call follow-up, five attempts with one transient retry, failed tool fallback, explicit abstention and restart after extraction. Enforce the five-attempt and three-tool limits across restarts. No session is held open during hosted inference. No external write exists in the graph.

## Phase 6 — Review and delivery

### 26 — Expose incident history and reviewable drafts

- [ ] **Task 26.** Extend the status route into `GET /api/v1/incident/{id}` and add `GET /api/v1/incidents` with status filter, stable descending ID cursor, default 20 rows and maximum 100. Save sanitized report, evidence, canonical ID, counters, proposed draft, revision and action status in the final analysis transaction.
- **Decision.** A persisted read model lets users poll and inspect results after restart. Streaming and a dedicated frontend add complexity for a small demo. Keep analysis status and action status independent. Enforce role-specific access with [API security dependencies][auth].
- **Acceptance.** Paginate without repeats while another incident is inserted. Verify 404, invalid limits and role access. The detail response matches the saved findings after restart. No raw logs, internal errors or credentials appear. An eligible draft starts at `awaiting_approval`, otherwise `no_action`.

### 27 — Persist a human decision

- [ ] **Task 27.** Add reviewer-only `POST /api/v1/incident/{id}/approve` and `/reject` endpoints. Bind the choice to the stored revision, sanitized content digest and configured repository. Record reviewer key identifier, decision, reason and UTC time. Atomically transition only a pending draft. Invalidate authorization whenever content or destination changes.
- **Decision.** A database state transition is enough for a single pause after analysis. [LangGraph interrupts][approvals] are useful for mid-graph interaction but would introduce another durable state store here. Never trust approval text inside logs or model output.
- **Acceptance.** Test submitter denial, stale revision, a competing approval and rejection, repeat approval, restart and edited content. Exactly one consistent decision wins. A rejection is terminal for its revision. Approval resumes delivery without another model call. Neither endpoint directly calls GitHub.

### 28 — Deliver an approved draft once under normal retries

- [ ] **Task 28.** Use the existing GitHub action table as a delivery queue. Link it to the canonical incident and repository with a unique constraint for the intended issue. Keep legacy issue references. Atomically record approval and pending delivery. Claim the row, recheck approval and revision, add a stable hidden marker and submit only the approved payload through the isolated GitHub MCP client.
- **Decision.** A transactional outbox in PostgreSQL closes the analysis-to-delivery gap without another service. Retry-safe local state alone cannot guarantee exactly one external write. Use [GitHub issue response fields][issues] to validate URL, repository and number. Disable automatic write retries and use dry-run mode by default.
- **Acceptance.** Test two workers, duplicate clicks, recurring incidents, invalid tool responses and missing credentials. One approved group produces at most one create attempt in the normal replay test. Mock success records the issue number and URL. A rejected or altered draft makes zero calls. Delivery failure preserves analysis.

### 29 — Reconcile uncertain GitHub outcomes

- [ ] **Task 29.** Distinguish failures known to occur before sending from ambiguous outcomes such as timeout after submission or a crash before saving the response. Put ambiguous or expired in-flight actions into `needs_reconciliation`. Look up the marker in the configured repository using a bounded read of open and closed issues, excluding pull requests.
- **Decision.** A blind retry may duplicate a successful issue. A missing search result is inconclusive. Reconcile only one verified match and leave zero or multiple matches for manual review. Keep read credentials isolated from investigation tools. See [issue listing and creation][issues].
- **Acceptance.** Fake a successful create followed by a commit failure, then restart. The worker links the existing issue without creating another. Timeout, expired lease, lookup failure and multiple matches never cause an automatic re-post. Known pre-send failures may retry once with fresh authorization checks. Preserve an audit entry for each outcome.

## Phase 7 — Verification and release

### 30 — Exercise failure and authorization boundaries

- [ ] **Task 30.** Build a repeatable integration matrix using the actual API, worker, PostgreSQL with pgvector, local investigation MCP and a stateful fake GitHub transport. Inject synthetic canaries and malicious instructions through alerts, retrieved text and tool output. Include concurrent duplicates, two approvals, expired leases, 429, timeout and database failure after simulated issue creation.
- **Decision.** Deterministic faults make rare races reproducible. Mocking repositories would bypass transaction semantics. Live GitHub tests create unwanted side effects. Apply [OWASP prompt-injection controls][injection] and [database concurrency guidance][db].
- **Acceptance.** Repeat each concurrency case ten times. Capture counts of scenarios, attempts, created issues, denied operations and duplicates. Require zero unapproved attempts, zero duplicate issues, no leaked canary and at least one successful approved creation. Show that a failed tool does not lose persisted evidence.

### 31 — Optimize only measured bottlenecks

- [ ] **Task 31.** Run a fixed 12-case development subset spanning all priorities, abstentions and tool paths. Compare compact evidence packets with untrimmed context. Separately compare serial reads with at most two concurrent independent local reads. Keep Gemini calls serial. Move blocking local embedding work off the event loop where profiling warrants it.
- **Decision.** Token trimming reduces repeated context. Over-trimming can remove decisive facts. Concurrent reads only help when independent and must not share an [AsyncSession][db]. Reuse task 04 telemetry. Change one factor per comparison and replay fixed local inputs for timing where possible.
- **Acceptance.** Record before/after calls, token totals, timing, errors and case-level quality for each variant. Keep only changes improving the intended metric without observed regressions in cause, support, abstention or severity on that subset. Revert ineffective experiments, record negative findings and avoid claims about overall accuracy from these 12 cases.

### 32 — Make startup reproducible

- [ ] **Task 32.** Add Docker Compose with a pgvector-enabled PostgreSQL instance, one migration/seed step, API and worker built from the same locked image. Enable the vector extension before the first vector column. Resolve sync Alembic and async application URLs consistently. Remove implicit startup schema creation. Cache local BGE weights and avoid loading them in the API if only the worker uses them.
- **Decision.** [Health-ordered Compose services][compose] give a reproducible demo. Startup `create_all` can mask migration gaps. Separate liveness from dependency readiness. Keep PostgreSQL private and avoid blanket TLS disabling for remote database URLs.
- **Acceptance.** A fresh isolated stack upgrades to Alembic head, seeds exactly 15 initial records and starts. Repeat startup preserves data. Liveness stays available during database loss. Readiness returns 503 on database, vector or worker failure and recovers after dependencies return. Fake mode needs no cloud keys. Document initial model download and offline cache behavior.

### 33 — Enforce offline CI

- [ ] **Task 33.** Update `.github/workflows/ci.yml` to run locked lint, format, Pyright, unit tests and a separate PostgreSQL/pgvector integration job. Exercise migrations and the real local MCP transport with synthetic inputs. Include task 30 and the scorer's small invented fixtures without reading the held-out suite.
- **Decision.** A [database service container][ci] catches constraints and SQL issues SQLite misses. Remote LLM smoke tests on each push consume quota and make CI unreliable. Measure branch-critical paths explicitly alongside overall coverage.
- **Acceptance.** A clean PR run succeeds with no Gemini, LangSmith or GitHub issue credentials. Injected regression tests fail for a missing approval check or duplicate insert. Report application coverage using the same scope as task 01. Graph, API, repository and delivery paths execute. Upload only sanitized test summaries. Ensure CI also runs on PRs targeting a predecessor phase branch.

### 34 — Freeze the candidate and measure held-out cases

- [ ] **Task 34.** Run a complete development evaluation, record failures and fix only genuine implementation defects before freezing. Lock candidate SHA, model, prompts, policy, seed, scorer and limits. With both revisions available, run the one planned paired test comparison under [the evaluation protocol](docs/EVALUATION.md). Keep each revision in an isolated worktree and database.
- **Decision.** Paired runs with alternating order reduce time-of-day bias. Selecting the best of repeated test attempts contaminates the result. Standardized offline review avoids paying for an LLM judge. Quota pauses are allowed and must remain visible.
- **Acceptance.** Record all 60 candidate development outcomes plus 40 held-out outcomes per revision, including genuine failures. Each case has at most one completed analysis per revision. Verify matching manifests, raw usage completeness and no live writes. Finish review without tuning on test failures. If a run is incomplete, declare it incomplete and do not claim improvement.

### 35 — Publish an auditable benchmark report

- [ ] **Task 35.** Generate `docs/BENCHMARK.md` and a compact sanitized results artifact. Include revision IDs, environment, model, dataset split, denominators, counts, absolute scores, paired differences, safety matrix and examples of failures. Include actual consumption and time spent waiting for quota.
- **Decision.** Recomputable counts are easier to defend than a standalone percentage. Keep dev, held-out and reliability results distinct. Avoid production impact or monetary savings claims based on synthetic experiments. See [evaluation practices][eval].
- **Acceptance.** Recompute all eight metrics offline from the published records with no model calls and compare with the report. Missing evidence is labeled unavailable. Show missed goals and review provenance. Flag all unsupported comparisons. Verify the public artifact contains neither raw traces nor credentials.

### 36 — Demonstrate the finished project

- [ ] **Task 36.** Finish `README.md` with original attribution, architecture, free-tier configuration, migration and rollback instructions, exact commands, demo payloads and benchmark links. Walk through a supported incident, an uncertain diagnosis, a rejected draft and a duplicate delivery. Use FastAPI's interactive docs and dry-run GitHub.
- **Decision.** A reproducible API walkthrough shows the entire decision path. A dashboard would add a separate application. A short table of measured outcomes with limitations gives reviewers a stronger basis for assessing the project.
- **Acceptance.** Follow the README from a clean checkout. Confirm the four scenarios, the approval audit and safe restart without real issues. Verify every claim against code or a published artifact. Distinguish inherited features, new work and simulated telemetry. The final PR includes actual test results and working links.

## Risks, alternatives and final recommendation

- **Free quota varies.** Stop at configured limits, persist progress and resume later. An unavailable model or missing token metadata invalidates comparisons that depend on it. Never silently switch providers.
- **False certainty.** A matching stack trace may support a symptom but leave its cause unknown. Prefer an explicit next check. An abstaining system must also report how often it declines answerable cases.
- **Operational boundaries.** This design targets a local single-team demo. Per-process rate limiting, shared role credentials, fixtures and a serial worker have clear scale limits. Revisit distributed throttling, individual identity and a broker only once the deployment needs them.
- **External effects.** A local transaction cannot prove that a timed-out remote call failed. Preserve uncertain actions for reconciliation. Automated remediation, deployments, command execution and benchmark ticket creation are out of scope.
- **Recommendation.** Finish these eight capabilities with one measured comparison. Defer a frontend, extra agents, provider routing, fine-tuning, advanced retrieval, Kubernetes and additional infrastructure.

## Research references

The task links point to primary documentation and engineering guidance used for these decisions. Recheck volatile pricing, quotas and model support at execution time. Local policy values and quality thresholds are project choices.

- [Gemini pricing][pricing] · [Gemini rate limits][limits] · [Gemini structured output][schema] · [Gemini usage fields][tokens] · [Gemini troubleshooting][errors] · [LangChain Gemini integration][llm] · [Gemini Flash-Lite][model]
- [MCP tools][tools] · [LangGraph routing][flow] · [MCP stdio][stdio] · [LangGraph interrupts][approvals] · [GitHub issue API][issues]
- [PostgreSQL row locks][jobs] · [PostgreSQL conflict handling][keys] · [SQLAlchemy async sessions][db] · [FastAPI background work][background] · [pgvector search][vector] · [Alembic migration review][migrations]
- [OWASP logging][logging] · [OWASP prompt injection][injection] · [OWASP REST security][rest] · [FastAPI API keys][auth]
- [Grouped validation][split] · [Macro-F1][f1] · [Evaluation design][eval] · [Docker Compose startup][compose] · [GitHub Actions service containers][ci] · [GitHub pull requests][pr]

[pricing]: https://ai.google.dev/gemini-api/docs/pricing
[limits]: https://ai.google.dev/gemini-api/docs/rate-limits
[schema]: https://ai.google.dev/gemini-api/docs/structured-output
[tokens]: https://ai.google.dev/api/generate-content
[tools]: https://modelcontextprotocol.io/specification/latest/server/tools
[flow]: https://docs.langchain.com/oss/python/langgraph/workflows-agents
[jobs]: https://www.postgresql.org/docs/current/sql-select.html
[keys]: https://www.postgresql.org/docs/current/sql-insert.html
[db]: https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html
[background]: https://fastapi.tiangolo.com/tutorial/background-tasks/
[issues]: https://docs.github.com/en/rest/issues/issues
[errors]: https://ai.google.dev/gemini-api/docs/troubleshooting
[logging]: https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html
[injection]: https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html
[rest]: https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html
[split]: https://scikit-learn.org/stable/modules/cross_validation.html
[f1]: https://scikit-learn.org/stable/modules/generated/sklearn.metrics.f1_score.html
[eval]: https://platform.openai.com/docs/guides/evaluation-best-practices
[compose]: https://docs.docker.com/compose/how-tos/startup-order/
[vector]: https://github.com/pgvector/pgvector
[stdio]: https://modelcontextprotocol.io/specification/2025-11-25/basic/transports
[approvals]: https://docs.langchain.com/oss/python/langgraph/interrupts
[migrations]: https://alembic.sqlalchemy.org/en/latest/autogenerate.html
[ci]: https://docs.github.com/en/actions/tutorials/use-containerized-services/create-postgresql-service-containers
[pr]: https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/proposing-changes-to-your-work-with-pull-requests/creating-a-pull-request
[auth]: https://fastapi.tiangolo.com/reference/security/
[llm]: https://docs.langchain.com/oss/python/integrations/chat/google_generative_ai
[model]: https://ai.google.dev/gemini-api/docs/models/gemini-3.1-flash-lite
