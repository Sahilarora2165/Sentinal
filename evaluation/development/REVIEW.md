# Development corpus review

Codex authored this public synthetic corpus by grouping incidents by mechanism and scenario lineage. The [manifest](manifest.json) orders 60 opaque case IDs across 15 families. Each family has four incidents, three diagnosable and one with insufficient evidence. P1, P2, P3, and P4 each have 15 cases.

[Alerts](alerts.json), [telemetry](telemetry.json), and [references](references.json) are separate files. The initial model input comes from the alert. Telemetry is scoped by case, service, environment, and time when tools are evaluated. References stay with the scorer. The synthetic round-trip example and the eight legacy extraction examples are outside this corpus.

The corpus includes five log-and-deployment investigations, three log-and-metrics investigations, one case with either a log or deployment as sufficient evidence, and four cases that need no tools. Three of the no-tool cases are expected rejections with a successful control. Four insufficient-evidence cases contain no telemetry. The other 56 cases include an in-window record from another service or environment.

The [development history seed](postmortems.json) contains 15 fictitious earlier incidents. Each shares a service and error signature with one development case and records a different mechanism. For example, the availability alert pairs with an earlier slow database replica even though current evidence shows CPU throttling. The receipt incident pairs with a read-only mount even though the current journal has no free blocks. These are matched-signature distractors. Their vector retrieval ranks have yet to be measured. The inherited deployment seed remains separate.

## Label review

Qwen3 4B Instruct ran locally through Ollama with cloud access disabled. It received each alert and its service-and-environment-matched telemetry, plus the rubric and cause vocabulary. It recorded priority and a cause code or abstention before the references were joined. Codex added a runtime setting snapshot to the calendar-tooltip case and a measured refresh count to the home-ranking case, then sent those two updated inputs for fresh blinded judgments.

On the final inputs, the reviewer agreed on priority for 47 of 60 cases, diagnosability for 50 of 60, and cause or abstention for 41 of 60. It agreed on both priority and cause or abstention for 34 of 60. Codex adjudicated the remaining 26 against the supplied observations and impact rubric. The [review record](review.json) preserves the model identity, artifact digests, judgments, and adjudications. This was an AI review of fixture labels and has no human sign-off.

An automated corpus check also verifies grouped counts, file digests, evidence windows, tool coverage, reviewer inventory, and adjudication coverage. The highest normalized token-sequence similarity was 0.400 between development alerts and 0.233 between an alert and a history summary. The novelty check includes both the development history and the inherited seed.

Run `uv run --frozen pytest -q tests/test_development_corpus.py` from the repository root. It reads the development fixtures and the inherited seed for the overlap check.
