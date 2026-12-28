import argparse

from app.core.prompt_registry import create_langsmith_client
from app.prompt_library.prompts import PROMPT_TEMPLATES


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="List or publish local Sentinel prompts."
    )
    parser.add_argument(
        "--publish", action="store_true", help="Push prompts to LangSmith."
    )
    args = parser.parse_args(argv)

    if not args.publish:
        for name in PROMPT_TEMPLATES:
            print(name)
        return

    client = create_langsmith_client()
    for name, prompt in PROMPT_TEMPLATES.items():
        print(client.push_prompt(name, object=prompt))


if __name__ == "__main__":
    main()
