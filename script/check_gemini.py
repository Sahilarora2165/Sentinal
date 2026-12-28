import argparse
import asyncio

from langsmith import tracing_context

from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.prompt_registry import PromptRegistry
from app.core.settings import settings
from app.llm.invocation import get_gemini_invoker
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

    asyncio.run(_check())
    print(f"{settings.gemini_model}: one synthetic structured response validated")


async def _check() -> None:
    invoker = get_gemini_invoker()
    prompt_id = Constants.LOG_ANALYZER_PROMPT
    with invoker.job(max_attempts=1), tracing_context(enabled=False):
        await invoker.invoke(
            LLMFactory.create(ModelType.LITE),
            Constants.LOG_ANALYZER_AGENT,
            prompt_id,
            LogAnalysisSchema,
            PromptRegistry().get_prompt(prompt_id),
            {"raw_payload": "ERROR service=synthetic-checkout endpoint=/cart timeout"},
        )


if __name__ == "__main__":
    main()
