import argparse

from langsmith import tracing_context

from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.prompt_registry import PromptRegistry
from app.core.settings import settings
from app.llm.llm_factory import LLMFactory
from app.schemas import LogAnalysisSchema


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run one synthetic Gemini request.")
    parser.add_argument(
        "--verified-free-tier",
        required=True,
        action="store_true",
        help="Confirm free project access and budget for one request in Google AI Studio.",
    )
    parser.parse_args(argv)

    if settings.gemini_model != Constants.GEMINI_3_1:
        parser.error(f"The smoke check requires {Constants.GEMINI_3_1}.")

    with tracing_context(enabled=False):
        llm = LLMFactory.create(ModelType.LITE)
        structured = llm.with_structured_output(
            LogAnalysisSchema, method="json_schema"
        ).bind(max_retries=1, timeout=20)
        prompt = PromptRegistry().get_prompt(Constants.LOG_ANALYZER_PROMPT)
        (prompt | structured).invoke(
            {"raw_payload": "ERROR service=synthetic-checkout endpoint=/cart timeout"}
        )
    print(f"{settings.gemini_model}: one synthetic structured response validated")


if __name__ == "__main__":
    main()
