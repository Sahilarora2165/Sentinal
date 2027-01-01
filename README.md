# Sentinel

Sentinel is a FastAPI service that analyzes incident logs. The existing LangGraph workflow extracts log fields, retrieves related postmortems, proposes a root cause, classifies severity, and drafts remediation guidance. The processing endpoint queues analysis in PostgreSQL and provides a polling URL. The analysis workflow can draft a GitHub issue for later review.

## Local API

Set two distinct random values for `SENTINEL_SUBMITTER_KEY` and `SENTINEL_REVIEWER_KEY` in the server environment or local `.env`. Generate each value independently, for example with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Start the single-process demo with `uv run --frozen python main.py`, which listens on `127.0.0.1:8002`. Open [the local API docs](http://127.0.0.1:8002/docs) to send requests from the same origin.

| Endpoint | `X-API-Key` | Input |
| --- | --- | --- |
| `POST /api/v1/incident` | Submitter key | JSON with nonblank `raw_payload` and optional `source`, plus an optional `Idempotency-Key` header |
| `POST /api/v1/incident/{id}/process` | Reviewer key | Incident ID in the path |
| `GET /api/v1/incident/{id}/status` | Reviewer key | Incident ID in the path |
| `POST /api/v1/incident/{id}/retry` | Reviewer key | Failed incident ID in the path |

`source` defaults to `webhook`. It is a client-provided label of 1–64 ASCII letters, digits, dots, underscores or hyphens, beginning with a letter or digit. The POST endpoints cap the full request body at 64 KiB, including chunked requests. A missing or invalid key returns 401, a key for the other role returns 403, and incomplete or duplicate server keys disable these endpoints with 503. Each key can make 30 requests per rolling minute in this process. HTTP 429 includes `Retry-After`. Restarting the process resets these counters. Health probes are public and return service status.

Use a stable, case-sensitive `Idempotency-Key` for each delivery and send it with the same `source` when retrying. Choose an opaque value of 1–128 ASCII letters, digits, dots, underscores, tildes or hyphens. The response returns the incident `id` and `delivery_key`. Without the header, each POST stores a new incident with a generated delivery key. Send that key on subsequent retries. Within the same stored source and key, the API compares payloads after redaction and line-ending normalization. A match returns the existing incident with HTTP 200. A different payload returns HTTP 409.

`POST /api/v1/incident/{id}/process` now returns HTTP 202 for queued or running work. It returns a small status response with `incident_id`, `status`, `status_url`, and `parsed_incident_id`. The `Location` header points to the same polling URL. Send the reviewer key on each GET to poll. The status can be `pending`, `queued`, `running`, `completed` or `failed`. A completed replay returns HTTP 200 with the existing parsed incident ID. A failed replay returns HTTP 200 with the failed status. Unknown IDs return HTTP 404 on both endpoints.

Clients that previously consumed the analysis directly from the POST response must switch to polling. A reviewer can retry a recoverable failure once if the recovery claim is still available. The retry returns HTTP 202 and the polling URL. Ineligible retries return HTTP 409, and unknown IDs return HTTP 404.

Sentinel masks configured API credentials, common credential fields and token shapes, email addresses, and common phone formats. New incident text is scrubbed before storage. Incident text and retrieved history are scrubbed before Gemini requests, including content read from older records. Existing stored records require separate cleanup. Submit synthetic or already sanitized incidents because pattern matching can miss sensitive values. Errors return server-generated request IDs and omit exception details.

The demo uses shared role keys with role-level access. Broader exposure requires TLS and stronger identity controls, such as individually attributable identities managed by an identity provider. Cross-origin browser access is disabled. [OWASP REST security guidance](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html) · [OWASP logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html)

### Database upgrade

Before upgrading or rolling back prompt versions, pause new submissions and let the current worker finish jobs with saved stages. Tasks 22–24 change the extraction, diagnosis and severity signatures. Task 25 adds an optional planner stage and saved reads to the existing JSON checkpoints, with no database migration. Drain those jobs before changing worker versions in either direction. The query below conservatively includes every job with a saved stage. Check for active work and saved stages before switching versions.

```sql
SELECT id, status, available_at
FROM raw_incidents
WHERE status = 'running'
   OR (status IN ('queued', 'failed') AND jsonb_array_length(stage_checkpoints) >= 1);
```

Allow deferred jobs to resume and review eligible failures with the old worker. Stop the worker and repeat the check before migration. Keep the saved checkpoints and request counters intact.

Stop the API before running `uv run --frozen alembic upgrade head` against the configured PostgreSQL database with pgvector. Task 12's migration locks the incident tables, preserves existing incident data, and assigns old rows reserved delivery keys without hashing historical payloads. Duplicate or orphaned parsed rows cause the upgrade to roll back with the affected raw incident ID. Review and resolve those records before retrying. Downgrading to `e13aa9d56a98` keeps incident rows and removes delivery keys, digests and the new constraints.

Task 13 adds the queue columns and maps old `processed` rows to `completed`, preserving saved analyses and findings. Downgrading to `06d26f3a9c12` removes the queue metadata and converts queued, running and failed rows to pending. Requeue those incidents after upgrading again.

To run the database acceptance checks, set `SENTINEL_TEST_DATABASE_URL` to a disposable PostgreSQL database with pgvector installed in `public`. Use a synchronous `postgresql://` URL and a role allowed to create schemas. Run `uv run --frozen pytest -q tests/test_incident_*_postgresql.py tests/test_postmortem_history.py`.

### Analysis worker

Apply the database migrations, configure the same database and Gemini settings for the worker, then run `uv run --frozen python -m app.worker` alongside the API. Use one serial worker for the demo. It claims the oldest eligible incident with a 120-second lease and runs analysis with a 90-second deadline. An expired job gets at most one recovery claim, shared with explicit reviewer retries. Stopping the worker mid-job leaves the claim eligible for recovery after the lease expires.

The worker commits each model attempt reservation before sending the request, including attempts with unknown outcomes after a crash. Quota pauses schedule the next eligible time and preserve completed stages without consuming a recovery claim. Each incident has at most five provider attempts across pauses and recovery. Results and findings are saved in one transaction under the active claim.

Let in-flight work finish and stop the worker before downgrading past revision `c21a69b7f408`. That downgrade removes the saved stage checkpoints, provider retry flag and deferral counter.

### Incident recurrence

Upgrade to Alembic revision `fe34ad840c19` before running the updated API and worker. On completion, each delivery saves its canonical raw incident ID and number of prior members in the same transaction as its findings. Grouping uses the recorded receipt times and a rolling 30-minute window. The first delivery committed to a group becomes its canonical incident. An older delivery outside the active window gets its own canonical ID and leaves that window in place.

Grouping requires a known service, environment and error plus a distinguishing route or application frame. Route templates and numeric or UUID IDs can match while literal segments and version markers remain significant. An incident with insufficient grouping fields gets its own canonical ID. Each delivery receives its own severity assessment. Older parsed rows retain their results and have empty recurrence fields. Downgrading to `c21a69b7f408` removes the recurrence data and preserves the incident and finding records.

## Investigation contracts

A tool request names one of three read-only tools and may lower its result limit. The application binds the fixture ID, service, environment and incident time from trusted incident context. Result validation checks that each observation matches that scope and falls within the tool's fixed window.

| Tool | Lookback | Maximum observations |
| --- | --- | --- |
| `search_logs` | 15 minutes | 5 |
| `get_service_metrics` | 15 minutes, split into 10-minute baseline and 5-minute recent windows | 2 |
| `list_deployments` | 60 minutes | 3 |

Results distinguish `ok`, `empty`, `unavailable` and `invalid`. Log and deployment evidence keeps its fixture record ID. Metric evidence is identified by its bound scope and window.

The read-only `search_logs` handler searches the bound synthetic fixture. It ranks normalized error matches first, then matching stack frames, newest timestamps, and ascending evidence IDs. Recent in-scope logs can supply context when neither hint matches. Repeated redacted lines from the same source keep one representative, while identical lines from separate sources remain distinct. Excerpts are redacted before clipping to 240 characters. Log text stays data in the structured response.

Use `investigation_session(scope, fixture)` from `app.mcp_client.investigation_mcp_client` as an async context manager. It starts one local FastMCP subprocess and binds the application's synthetic `CaseTelemetry` to the investigation. Call `await client.call({"tool": "search_logs", "limit": 3})` inside the context. The client validates each result and returns `unavailable` for protocol errors, malformed output or a two-second tool timeout. Exiting the context closes the session and reaps the child. The child environment uses the MCP SDK's OS allowlist and a fixed project import path. Its temporary working directory isolates the session from the project's `.env`. GitHub tools run in a separate subprocess.

The first model request extracts incident fields and returns an objective code and zero to two ordered, distinct tool names. The graph skips MCP for an empty list. An extra tool, duplicate, unknown name or argument invalidates the whole response before dispatch. The attempt log records rejected names with unknown values masked.

### Bind synthetic telemetry to the worker

1. Optionally set `SENTINEL_INVESTIGATION_DIR` to a private, worker-readable directory outside the checkout. Keep it specific to one database. Leave it empty to analyze alerts without telemetry.
2. After submitting a synthetic incident and before queuing it, write a file named after its database ID, for example `42.json`. Use the JSON representation of [InvestigationInput](mcp_servers/investigation/server.py) with a trusted scope and matching [CaseTelemetry](evaluation/case_contract.py). A minimal empty fixture looks like this.

```json
{
  "scope": {"fixture_id": "example", "service": "checkout", "environment": "test", "incident_at": "2026-12-01T00:00:00Z"},
  "fixture": {"case_id": "example", "records": []}
}
```

3. Keep the file unchanged across restarts. The worker selects the file by database ID. Neither the submitted payload nor a model response can choose the path or change scope. Missing or invalid bindings reject reads and allow alert-only diagnosis. A changed or missing binding after saved reads stops recovery to prevent mixing evidence.

Direct graph callers can pass a validated `InvestigationInput` as `config["configurable"]["investigation"]`. One stdio session serves the initial reads and any follow-up. Empty, failed or conflicting observations can trigger one additional planner request if at least three provider attempts remain. It can select one unused read or stop. The graph executes at most three distinct reads. An ordinary analysis uses three model requests, a follow-up uses four, and one transient retry is shared across the job. The optional planner preserves the last two attempts for diagnosis and triage.

The worker reserves each read under the active lease before dispatch and saves its bounded result with the extraction checkpoint. Recovery revalidates saved results and treats an interrupted read as unavailable. A successful save clears the checkpoints. The root-cause finding retains the objective, route, requested, rejected and confirmed tool calls, statuses, evidence IDs, follow-up trigger and stop reason. Analysis never publishes a GitHub issue.

## Model and prompts

Both analysis roles use `GEMINI_MODEL`, which defaults to `gemini-3.1-flash-lite`. Use `GEMINI_MODEL` for overrides previously set with `GEMINI_REASONING_MODEL`. Set `GOOGLE_API_KEY` and positive values for `GEMINI_REQUESTS_PER_MINUTE`, `GEMINI_INPUT_TOKENS_PER_MINUTE`, and `GEMINI_REQUESTS_PER_DAY` below the verified project's limits. The four versioned prompts are stored in [the prompt library](app/prompt_library/prompts.py) and rendered locally.

Run `uv run --frozen python -m script.push_prompt` to list the prompt versions. Pass `--publish` to publish them with a configured LangSmith key. To opt in to an incident-level timing trace, export `LANGSMITH_TRACING=true` and configure LangSmith credentials in the process environment.

Run workers for the same Gemini project on one host with the same persistent `GEMINI_BUDGET_PATH`. The SQLite ledger counts reserved attempts across restarts and resets the daily allowance at midnight Pacific time. The invocation ledger tracks provider cooldown separately from the API's role rate limit. Input sizing drops lower-ranked postmortems first and rejects oversized input when the incident fields and closest evidence cannot fit.

Gemini events go to the application log with run and incident IDs, prompt and schema hashes, durations, attempt outcomes, and reported token counts. Missing usage is null. Keep any previously generated response logs private.

The optional Gemini smoke check uses one synthetic extraction request. First confirm free access for the configured key's project and sufficient project quota in [Google AI Studio](https://aistudio.google.com/rate-limit?timeRange=last-28-days) under the [evaluation protocol](docs/EVALUATION.md#free-tier-execution). Then run `uv run --frozen python -m script.check_gemini --verified-free-tier`.

### Postmortem history

Apply `uv run --frozen alembic upgrade head`, then run `uv run --frozen python -m script.seed_postmortems` to load the 15 curated synthetic postmortems. Rerunning the seed preserves existing IDs and fills missing verification metadata for exact seed records. Add a `verified_resolution` only when the historical resolution is explicitly verified. A proposed fix or a closed issue alone provides insufficient verification.

Root-cause analysis uses local BGE embeddings and retrieves up to two exact cosine matches at distances of 0.35 or less. Findings record the redacted summaries, IDs and distances as historical analogies. Verified prior resolutions are available when the service and error type match. The prompt receives the committed prior-occurrence count visible when diagnosis starts. Recurrence membership still commits atomically with findings.

### Diagnosis and abstention

The v3 diagnosis prompt receives the redacted alert under `alert-<incident_id>` and any read results validated against the incident scope. The current evidence block is limited to 960 UTF-8 bytes within the existing request budget. Oversized blocks shorten text first, then omit trailing observations if necessary. Only the displayed evidence can be cited. Historical matches and extracted fields cannot serve as current citations.

A `diagnosed` finding has one cause code, a hypothesis and at least one current citation. Each citation must reproduce a nonblank excerpt of at most 240 characters or the exact named numeric value in its metric window. Unknown IDs, mismatches, conflicting measurements for the same window or a model-reported contradiction result in `insufficient_evidence`. Triage still runs and returns a next check with no cause code, fix or issue draft.

The root-cause finding and response mapper expose `diagnosis_status`, `cause_code`, `citations`, `cited_evidence_ids`, `evidence_checks` and `next_check`. The planner's `evidence_ids` still lists all returned tool observations. Citation checks establish that the observation exists and matches. Whether it justifies the conclusion requires [independent review](docs/EVALUATION.md). No database migration is needed for these JSON findings.

### Impact and next steps

The final Gemini request classifies observed impact and selects a read-only check. The application saves separate severity and remediation findings. No migration is required. For reliable escalation, include explicit facts in the JSON string sent as `raw_payload`, for example `{"observed_impact":"widespread_outage","service_criticality":"critical"}`.

- Supply `observed_impact` as a description or one of `widespread_outage`, `significant`, `limited`, `minor` or `unknown`. Set `service_criticality` to `critical` or `standard` when known. Text logs can include an `Impact:` line. Free-text outage detection is conservative and can miss unfamiliar wording.
- Widespread loss of a critical service triggers P1 and immediate escalation guidance even with an unknown cause. Other widespread outages and significant disruptions are P2, limited degradation is P3 and minor impact is P4. Missing impact stays `unknown` with provisional P3 and zero severity confidence. Repetition alone cannot establish impact.
- Local templates supply the recommendation, verification step and optional issue title and body. Missing impact, abstention, a no-action choice or cause or action confidence below 0.5 suppresses the draft. This threshold is an uncalibrated safety rule. The graph never runs commands or publishes issues.

## Provenance

The application is based on ARUN NIVAAS AR C's [Sentinel Incident Response repository](https://github.com/arun-nivaas/Sentinel-incident-response/tree/ff8803964841a804d634ec7236626f8f989de5a5). The incident API, analysis workflow, postmortem retrieval, and GitHub MCP integration come from that upstream project. The original MIT terms and copyright notice are in [LICENSE](LICENSE).

The portfolio work so far consists of setup changes, the [implementation roadmap](PLAN.md), and the [evaluation protocol](docs/EVALUATION.md).
