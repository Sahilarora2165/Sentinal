# Sentinel

Sentinel is a FastAPI service that analyzes incident logs. The existing LangGraph workflow extracts log fields, retrieves related postmortems, proposes a root cause, classifies severity, and drafts remediation guidance. The processing endpoint queues analysis in PostgreSQL and provides a polling URL. The analysis workflow can draft a GitHub issue for later review.

## Local API

Set two distinct random values for `SENTINEL_SUBMITTER_KEY` and `SENTINEL_REVIEWER_KEY` in the server environment or local `.env`. Generate each value independently, for example with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Start the single-process demo with `uv run --frozen python main.py`, which listens on `127.0.0.1:8002`. Open [the local API docs](http://127.0.0.1:8002/docs) to send requests from the same origin.

| Endpoint | `X-API-Key` | Input |
| --- | --- | --- |
| `POST /api/v1/incident` | Submitter key | JSON with nonblank `raw_payload` and optional `source`, plus an optional `Idempotency-Key` header |
| `POST /api/v1/incident/{id}/process` | Reviewer key | Incident ID in the path |
| `GET /api/v1/incident/{id}/status` | Reviewer key | Incident ID in the path |

`source` defaults to `webhook`. It is a client-provided label of 1–64 ASCII letters, digits, dots, underscores or hyphens, beginning with a letter or digit. Both POST endpoints cap the full request body at 64 KiB, including chunked requests. A missing or invalid key returns 401, a key for the other role returns 403, and incomplete or duplicate server keys disable these endpoints with 503. Each key can make 30 requests per rolling minute in this process. HTTP 429 includes `Retry-After`. Restarting the process resets these counters. Health probes are public and return service status.

Use a stable, case-sensitive `Idempotency-Key` for each delivery and send it with the same `source` when retrying. Choose an opaque value of 1–128 ASCII letters, digits, dots, underscores, tildes or hyphens. The response returns the incident `id` and `delivery_key`. Without the header, each POST stores a new incident with a generated delivery key. Send that key on subsequent retries. Within the same stored source and key, the API compares payloads after redaction and line-ending normalization. A match returns the existing incident with HTTP 200. A different payload returns HTTP 409.

`POST /api/v1/incident/{id}/process` now returns HTTP 202 for queued or running work. It returns a small status response with `incident_id`, `status`, `status_url`, and `parsed_incident_id`. The `Location` header points to the same polling URL. Send the reviewer key on each GET to poll. The status can be `pending`, `queued`, `running`, `completed` or `failed`. A completed replay returns HTTP 200 with the existing parsed incident ID. A failed replay returns HTTP 200 with the failed status. Unknown IDs return HTTP 404 on both endpoints.

Clients that previously consumed the analysis directly from the POST response must switch to polling. At the Task 13 checkpoint, new jobs remain queued until the worker is added in Task 14.

Sentinel masks configured API credentials, common credential fields and token shapes, email addresses, and common phone formats. New incident text is scrubbed before storage. Incident text and retrieved history are scrubbed before Gemini requests, including content read from older records. Existing stored records require separate cleanup. Submit synthetic or already sanitized incidents because pattern matching can miss sensitive values. Errors return server-generated request IDs and omit exception details.

The demo uses shared role keys with role-level access. Broader exposure requires TLS and stronger identity controls, such as individually attributable identities managed by an identity provider. Cross-origin browser access is disabled. [OWASP REST security guidance](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html) · [OWASP logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html)

### Database upgrade

Stop the API before running `uv run --frozen alembic upgrade head` against the configured PostgreSQL database with pgvector. Task 12's migration locks the incident tables, preserves existing incident data, and assigns old rows reserved delivery keys without hashing historical payloads. Duplicate or orphaned parsed rows cause the upgrade to roll back with the affected raw incident ID. Review and resolve those records before retrying. Downgrading to `e13aa9d56a98` keeps incident rows and removes delivery keys, digests and the new constraints.

Task 13 adds the queue columns and maps old `processed` rows to `completed`, preserving saved analyses and findings. Downgrading to `06d26f3a9c12` removes the queue metadata and converts queued, running and failed rows to pending. Requeue those incidents after upgrading again.

To run the database acceptance checks, set `SENTINEL_TEST_DATABASE_URL` to a disposable PostgreSQL database with pgvector installed in `public`. Use a synchronous `postgresql://` URL and a role allowed to create schemas. Run `uv run --frozen pytest -q tests/test_incident_delivery_postgresql.py tests/test_incident_queue_postgresql.py`.

## Model and prompts

Both analysis roles use `GEMINI_MODEL`, which defaults to `gemini-3.1-flash-lite`. Use `GEMINI_MODEL` for overrides previously set with `GEMINI_REASONING_MODEL`. Set `GOOGLE_API_KEY` and positive values for `GEMINI_REQUESTS_PER_MINUTE`, `GEMINI_INPUT_TOKENS_PER_MINUTE`, and `GEMINI_REQUESTS_PER_DAY` below the verified project's limits. The four versioned prompts are stored in [the prompt library](app/prompt_library/prompts.py) and rendered locally.

Run `uv run --frozen python -m script.push_prompt` to list the prompt versions. Pass `--publish` to publish them with a configured LangSmith key. To opt in to an incident-level timing trace, export `LANGSMITH_TRACING=true` and configure LangSmith credentials in the process environment.

Run workers for the same Gemini project on one host with the same persistent `GEMINI_BUDGET_PATH`. The SQLite ledger counts reserved attempts across restarts and resets the daily allowance at midnight Pacific time. The invocation ledger tracks provider cooldown separately from the API's role rate limit. Input sizing drops lower-ranked postmortems first and rejects oversized input when the incident fields and closest evidence cannot fit.

Gemini events go to the application log with run and incident IDs, prompt and schema hashes, durations, attempt outcomes, and reported token counts. Missing usage is null. Keep any previously generated response logs private.

The optional Gemini smoke check uses one synthetic extraction request. First confirm free access for the configured key's project and sufficient project quota in [Google AI Studio](https://aistudio.google.com/rate-limit?timeRange=last-28-days) under the [evaluation protocol](docs/EVALUATION.md#free-tier-execution). Then run `uv run --frozen python -m script.check_gemini --verified-free-tier`.

## Provenance

The application is based on ARUN NIVAAS AR C's [Sentinel Incident Response repository](https://github.com/arun-nivaas/Sentinel-incident-response/tree/ff8803964841a804d634ec7236626f8f989de5a5). The incident API, analysis workflow, postmortem retrieval, and GitHub MCP integration come from that upstream project. The original MIT terms and copyright notice are in [LICENSE](LICENSE).

The portfolio work so far consists of setup changes, the [implementation roadmap](PLAN.md), and the [evaluation protocol](docs/EVALUATION.md).
