import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from evaluation import runner
from evaluation.capture import CaptureError, CaseCheckpoint, exclusive
from evaluation.run_contract import AttemptRecord, RunRecord
from evaluation.runner import (
    ProviderFailure,
    QuotaPause,
    build_manifest,
    fake_inference,
    load_development,
    run_cases,
)

ROOT = Path(__file__).resolve().parents[1]


async def test_resume_runs_only_the_unfinished_cases(tmp_path):
    dataset = load_development(ROOT, limit=5)
    manifest = build_manifest(ROOT, dataset, run_id="resume-five")
    seen = []

    async def interrupt(alert, journal):
        seen.append(alert.case_id)
        if len(seen) == 3:
            raise KeyboardInterrupt
        return await fake_inference(alert, journal)

    with pytest.raises(KeyboardInterrupt):
        await run_cases(dataset, manifest, interrupt, tmp_path)

    cases = tmp_path / manifest.run_id / "cases"
    saved = {path.name: path.read_bytes() for path in cases.glob("*.json")}
    assert len(saved) == 2
    for data in saved.values():
        result = RunRecord.model_validate_json(data)
        assert result.attempts[0].usage is not None
        assert result.attempts[0].usage.total_tokens == 24
    seen.clear()

    async def track(alert, journal):
        seen.append(alert.case_id)
        return await fake_inference(alert, journal)

    result = await run_cases(dataset, manifest, track, tmp_path)
    assert result.complete == 5
    assert seen == list(manifest.case_ids[2:])
    assert all((cases / name).read_bytes() == data for name, data in saved.items())


@pytest.mark.parametrize(
    ("attribute", "new_value"),
    [
        ("manifest_sha256", "0" * 64),
        ("prompt_sha256", "0" * 64),
        ("source_sha256", "0" * 64),
        ("revision", "0" * 40),
        ("model", "another-model"),
    ],
)
async def test_rejects_changed_manifests_before_inference(
    tmp_path, attribute, new_value
):
    dataset = load_development(ROOT, limit=1)
    manifest = build_manifest(ROOT, dataset, run_id="pinned-run")
    await run_cases(dataset, manifest, fake_inference, tmp_path)
    changed = manifest.model_copy(update={attribute: new_value})
    if attribute == "manifest_sha256":
        dataset = runner.Dataset(dataset.version, new_value, dataset.alerts)
    infer = AsyncMock()
    with pytest.raises(CaptureError, match=f"Run manifest changed: {attribute}"):
        await run_cases(dataset, changed, infer, tmp_path)
    infer.assert_not_awaited()


async def test_invalid_provider_error_and_quota_pause_have_distinct_records(tmp_path):
    dataset = load_development(ROOT, limit=3)
    manifest = build_manifest(ROOT, dataset, run_id="outcomes")
    retry_at = datetime.now(UTC) + timedelta(hours=1)

    async def fail(alert, journal):
        if alert.case_id == manifest.case_ids[0]:
            return {"case_id": alert.case_id, "status": "broken"}
        if alert.case_id == manifest.case_ids[1]:
            raise ProviderFailure("sensitive provider detail")
        raise QuotaPause(retry_at)

    result = await run_cases(dataset, manifest, fail, tmp_path)
    directory = tmp_path / manifest.run_id
    cases = directory / "cases"
    assert result.complete == 2 and result.retry_at == retry_at
    records = {
        record.prediction.status
        for path in cases.glob("*.json")
        if (record := RunRecord.model_validate_json(path.read_bytes()))
    }
    assert records == {"invalid_response", "provider_error"}
    assert all(
        b"sensitive provider detail" not in path.read_bytes()
        for path in cases.glob("*.json")
    )
    pending = CaseCheckpoint.model_validate_json(
        (directory / "in-progress.json").read_bytes()
    )
    assert pending.pause is not None
    assert pending.pause.prediction.status == "quota_paused"
    assert pending.pause.request_count == 0

    infer = AsyncMock()
    assert await run_cases(dataset, manifest, infer, tmp_path) == result
    infer.assert_not_awaited()


async def test_interrupted_provider_attempt_stays_counted_and_is_never_resent(tmp_path):
    dataset = load_development(ROOT, limit=1)
    manifest = build_manifest(ROOT, dataset, run_id="interrupted")

    async def interrupt(alert, journal):
        journal.begin_attempt(
            AttemptRecord(
                attempt=1,
                stage="example",
                started_at=datetime.now(UTC),
                duration_ms=0,
                status="cancelled",
                prompt_id="example-v1",
                prompt_sha256=manifest.prompt_sha256,
                schema_sha256=manifest.schema_sha256,
            )
        )
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        await run_cases(dataset, manifest, interrupt, tmp_path)
    infer = AsyncMock()
    assert (await run_cases(dataset, manifest, infer, tmp_path)).complete == 1
    infer.assert_not_awaited()
    path = tmp_path / manifest.run_id / "cases" / f"{manifest.case_ids[0]}.json"
    capture = RunRecord.model_validate_json(path.read_bytes())
    assert capture.prediction.status == "cancelled"
    assert capture.request_count == 1
    assert capture.attempts[0].usage is None


async def test_second_writer_cannot_enter_same_run(tmp_path):
    dataset = load_development(ROOT, limit=1)
    manifest = build_manifest(ROOT, dataset, run_id="locked")
    directory = tmp_path / manifest.run_id
    directory.mkdir()
    infer = AsyncMock()
    with (
        exclusive(directory / ".lock"),
        pytest.raises(CaptureError, match="holds the evaluation lock"),
    ):
        await run_cases(dataset, manifest, infer, tmp_path)
    infer.assert_not_awaited()


async def test_default_cli_reads_only_development_inputs(tmp_path, monkeypatch):
    read_bytes = Path.read_bytes

    def guard(path):
        assert "test" not in path.parts
        assert path.name != "references.json"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", guard)
    monkeypatch.setattr(runner, "OUTPUT", tmp_path)
    assert await runner.main(["--limit", "1", "--run-id", "offline-cli"]) == 0
    directory = tmp_path / "offline-cli"
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["mode"] == "fake" and manifest["split"] == "development"
    assert len(list((directory / "cases").glob("*.json"))) == 1


@pytest.mark.parametrize(
    "args",
    [
        ["--live"],
        ["--live", "--budget", "4", "--confirm-free-tier"],
        ["--live", "--run-id", "test", "--confirm-free-tier"],
        ["--live", "--run-id", "test", "--budget", "0", "--confirm-free-tier"],
        ["--live", "--run-id", "test", "--budget", "4"],
        ["--budget", "4"],
    ],
)
async def test_cli_gates_live_before_loading_inputs(monkeypatch, args):
    def forbidden(*args, **kwargs):
        pytest.fail("An invalid live request reached the dataset loader")

    monkeypatch.setattr(runner, "load_development", forbidden)
    with pytest.raises(SystemExit) as result:
        await runner.main(args)
    assert result.value.code == 2
