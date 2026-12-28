from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langsmith import Client

from app.core.constant import Constants
from app.prompt_library.prompts import (
    LOG_ANALYZER_PROMPT,
    REMEDIATION_PROMPT,
    ROOT_CAUSE_PROMPT,
    SEVERITY_PROMPT,
)

load_dotenv()

client = Client()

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

print(client.push_prompt(Constants.LOG_ANALYZER_PROMPT, object=log_analyzer_prompt))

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

print(client.push_prompt(Constants.ROOT_CAUSE_PROMPT, object=root_cause_prompt))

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

print(client.push_prompt(Constants.SEVERITY_PROMPT, object=severity_prompt))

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

print(client.push_prompt(Constants.REMEDIATION_PROMPT, object=remediation_prompt))
