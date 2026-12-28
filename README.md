# Sentinel

Sentinel is a FastAPI service that analyzes incident logs. The existing LangGraph workflow extracts log fields, retrieves related postmortems, proposes a root cause, classifies severity, and drafts remediation guidance. Processing saves the analysis and returns a draft issue body. The issue URL and number are null because processing ends before publication.

## Model and prompts

Both analysis roles use `GEMINI_MODEL`, which defaults to `gemini-3.1-flash-lite`. Use `GEMINI_MODEL` for overrides previously set with `GEMINI_REASONING_MODEL`. Set `GOOGLE_API_KEY` and positive values for `GEMINI_REQUESTS_PER_MINUTE`, `GEMINI_INPUT_TOKENS_PER_MINUTE`, and `GEMINI_REQUESTS_PER_DAY` below the verified project's limits. The four versioned prompts are stored in [the prompt library](app/prompt_library/prompts.py) and rendered locally.

Run `uv run --frozen python -m script.push_prompt` to list the prompt versions. Pass `--publish` to publish them with a configured LangSmith key. To opt in to an incident-level timing trace, export `LANGSMITH_TRACING=true` and configure LangSmith credentials in the process environment.

Run workers for the same Gemini project on one host with the same persistent `GEMINI_BUDGET_PATH`. The SQLite ledger counts reserved attempts across restarts and resets the daily allowance at midnight Pacific time. The process endpoint returns HTTP 429 with `Retry-After` when the project budget or provider cooldown blocks a request. Input sizing drops lower-ranked postmortems first and rejects oversized input when the incident fields and closest evidence cannot fit.

Gemini events go to the application log with run and incident IDs, prompt and schema hashes, durations, attempt outcomes, and reported token counts. Missing usage is null. Keep any previously generated response logs private.

The optional Gemini smoke check uses one synthetic extraction request. First confirm free access for the configured key's project and sufficient project quota in [Google AI Studio](https://aistudio.google.com/rate-limit?timeRange=last-28-days) under the [evaluation protocol](docs/EVALUATION.md#free-tier-execution). Then run `uv run --frozen python -m script.check_gemini --verified-free-tier`.

## Provenance

The application is based on ARUN NIVAAS AR C's [Sentinel Incident Response repository](https://github.com/arun-nivaas/Sentinel-incident-response/tree/ff8803964841a804d634ec7236626f8f989de5a5). The incident API, analysis workflow, postmortem retrieval, and GitHub MCP integration come from that upstream project. The original MIT terms and copyright notice are in [LICENSE](LICENSE).

The portfolio work so far consists of setup changes, the [implementation roadmap](PLAN.md), and the [evaluation protocol](docs/EVALUATION.md).
