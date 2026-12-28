# Held-out corpus seal

The public, synthetic [held-out manifest](manifest.json) seals `sentinel-held-out-v1`. The corpus has 40 incidents across ten mechanism families, with three diagnosable incidents and one insufficient-evidence incident in each family. There are ten incidents at each priority from P1 to P4. Codex authored and reviewed the fixtures before sealing.

[Alerts](alerts.json) are the initial model input. [Telemetry](telemetry.json) provides observations for bounded tools, and [references](references.json) provide the scorer's labels. The manifest records the split, ordered case and family IDs, aggregate counts, and SHA-256 digests of the three files. Use the [evaluation protocol](../../docs/EVALUATION.md#building-the-100-scenarios) for access and inference rules.

## Construction review

Codex checked the diagnoses and abstentions against their observations, assigned priority from visible impact, and reviewed the minimal tool sets and next steps. For example, the DNS family concerns a resolver retaining an earlier NXDOMAIN response while authoritative DNS already serves the record. The development cache families concern application objects. The read-replica family concerns a successful write whose commit is temporarily invisible to a routed reader. Historical replica incidents describe unavailable or slow reads or transaction retries. The benign family concerns documented skips of complete empty batch windows, with successful controls or an audit tally. The inherited benign history covers parser rejection, rate limiting and a deprecated field.

The authoring check validated every record and evidence reference against the case contracts. Supporting telemetry is scoped to the relevant service, environment, and lookback window. The corpus has eight multi-tool cases, one case with two independently sufficient tools, and three no-tool benign cases. Three insufficient-evidence cases have empty telemetry. All 34 cases with telemetry have at least one distractor from another service or environment.

Before sealing, the author reviewed scenario lineage against the 60 development alerts, both 15-entry history seeds, and the eight legacy extraction examples. The automated comparison found no shared family IDs or cause codes with development and no reused service names across these controls. It compared lowercase alphabetic token sequences with a near-copy threshold of 0.85, testing both alert text alone and alert text with its impact. The maxima were 0.345 against development alerts (2,400 case pairs), 0.189 against development history (600), 0.177 against inherited history (600), and 0.083 against extraction smoke examples (320). Within the held-out alerts the maximum was 0.286 across 780 case pairs.

## Development isolation

The development corpus checks use their own manifest, fixtures, review, and history seed. Routine CI collects tests only under `tests/`, where contract coverage uses the invented example and development fixtures. With operating-system permissions denying access to every path in this directory, `uv run --frozen pytest -q tests/test_evaluation_contract.py tests/test_development_corpus.py` passed all 31 focused tests and `uv run --frozen pytest -q` passed all 111 tests on Python 3.11. Held-out inference is reserved for Task 34.
