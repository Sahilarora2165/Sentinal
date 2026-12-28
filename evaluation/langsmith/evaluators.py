from typing import Any, Dict

from langsmith.schemas import Example, Run
from pydantic import ValidationError

from app.schemas import LogAnalysisSchema


def field_accuracy_evaluator(run: Run, example: Example) -> Dict[str, Any]:

    expected = example.outputs or {}
    actual = run.outputs or {}

    if not expected:
        return {
            "key": "field_accuracy",
            "score": None,
            "comment": "No reference outputs available",
        }

    correct = 0
    total = 0
    for field_name, expected_value in expected.items():
        total += 1
        actual_value = actual.get(field_name)
        if isinstance(expected_value, str):
            match = (
                isinstance(actual_value, str)
                and expected_value.strip().lower() == actual_value.strip().lower()
            )
        else:
            match = expected_value == actual_value
        if match:
            correct += 1

    score = correct / total if total else 0.0
    return {"key": "field_accuracy", "score": score}


def schema_validity_evaluator(run: Run, example: Example) -> Dict[str, Any]:

    invalid = {"key": "schema_validity", "score": 0.0}
    if run.error is not None or not run.outputs:
        return invalid
    try:
        LogAnalysisSchema.model_validate(run.outputs, strict=True, extra="forbid")
    except ValidationError:
        return invalid
    return {"key": "schema_validity", "score": 1.0}
