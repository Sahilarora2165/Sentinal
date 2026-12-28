from langchain_core.prompts import ChatPromptTemplate

from app.core.constant import Constants
from app.core.prompt_registry import create_langsmith_client
from app.prompt_library.prompts import (
    LOG_ANALYZER_PROMPT,
    REMEDIATION_PROMPT,
    ROOT_CAUSE_PROMPT,
    SEVERITY_PROMPT,
)

# Log Analyzer

log_analyzer_prompt = ChatPromptTemplate.from_messages(
    [
        ("system", LOG_ANALYZER_PROMPT),
        (
            "human",
            "### RAW LOG:\n{raw_payload}\n\nExtract all relevant fields precisely.",
        ),
    ]
)

# RootCause Analyzer

root_cause_prompt = ChatPromptTemplate.from_messages(
    [
        ("system", ROOT_CAUSE_PROMPT),
        (
            "human",
            (
                "### INCIDENT DETAILS:\n"
                "Service: {service_name}\n"
                "Error type: {error_type}\n"
                "Stack trace: {stack_trace}\n"
                "Endpoint: {endpoint}\n"
                "Occurrence count: {occurrence_count}\n"
                "Recurrence count: {recurrence_count}\n\n"
                "### RELATED POSTMORTEMS:\n{retrieved_context}\n\n"
                "Analyze the incident and use the related postmortems as supporting context when relevant."
            ),
        ),
    ]
)

# Severity Analyzer

severity_prompt = ChatPromptTemplate.from_messages(
    [
        ("system", SEVERITY_PROMPT),
        (
            "human",
            (
                "### INCIDENT DETAILS:\n"
                "Service: {service_name}\n"
                "Error type: {error_type}\n"
                "Endpoint: {endpoint}\n"
                "Occurrence count: {occurrence_count}\n\n"
                "### ROOT CAUSE ANALYSIS:\n"
                "Hypothesis: {root_cause_hypothesis}\n\n"
                "Classify the severity."
            ),
        ),
    ]
)

# Remediation Analyzer

remediation_prompt = ChatPromptTemplate.from_messages(
    [
        ("system", REMEDIATION_PROMPT),
        (
            "human",
            (
                "### INCIDENT SUMMARY:\n"
                "Service: {service_name}\n"
                "Error type: {error_type}\n"
                "Stack trace: {stack_trace}\n"
                "Endpoint: {endpoint}\n"
                "Occurrence count: {occurrence_count}\n\n"
                "### ROOT CAUSE:\n{root_cause_hypothesis} "
                "(confidence: {root_cause_confidence})\n\n"
                "### SEVERITY:\n{severity_level} — {severity_reasoning} "
                "(confidence: {severity_confidence})\n\n"
                "Provide a suggested fix and a GitHub issue body."
            ),
        ),
    ]
)

if __name__ == "__main__":
    client = create_langsmith_client()
    for name, prompt in (
        (Constants.LOG_ANALYZER_PROMPT, log_analyzer_prompt),
        (Constants.ROOT_CAUSE_PROMPT, root_cause_prompt),
        (Constants.SEVERITY_PROMPT, severity_prompt),
        (Constants.REMEDIATION_PROMPT, remediation_prompt),
    ):
        print(client.push_prompt(name, object=prompt))
