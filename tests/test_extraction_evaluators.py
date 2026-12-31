from datetime import UTC, datetime
from uuid import uuid4

import pytest
from langsmith.schemas import Example, Run

from evaluation.langsmith.evaluators import (
    field_accuracy_evaluator,
    schema_validity_evaluator,
)


def make_run(outputs, error=None):
    return Run(
        id=uuid4(),
        name="synthetic-extraction",
        run_type="chain",
        start_time=datetime.now(UTC),
        inputs={},
        outputs=outputs,
        error=error,
    )


@pytest.mark.parametrize(
    ("outputs", "error", "score"),
    [
        ({"service_name": "demo", "occurrence_count": 2}, None, 1.0),
        ({"service_name": None, "occurrence_count": None}, None, 1.0),
        ({"occurrence_count": 0}, None, 0.0),
        ({"occurrence_count": "2"}, None, 0.0),
        ({"service_name": ["demo"]}, None, 0.0),
        ({"unexpected_field": "demo"}, None, 0.0),
        ({}, None, 0.0),
        (None, None, 0.0),
        ({"service_name": "demo"}, "provider error", 0.0),
    ],
)
def test_schema_validity_checks_actual_output(outputs, error, score):
    if outputs:
        outputs = {
            "investigation_objective": "alert_sufficient",
            "requested_tools": [],
        } | outputs
    example = Example(id=uuid4(), dataset_id=uuid4(), inputs={})
    assert (
        schema_validity_evaluator(make_run(outputs, error), example)["score"] == score
    )


def test_incorrect_field_type_cannot_crash_accuracy():
    example = Example(
        id=uuid4(), dataset_id=uuid4(), inputs={}, outputs={"service_name": "demo"}
    )
    assert (
        field_accuracy_evaluator(make_run({"service_name": 5}), example)["score"] == 0
    )
