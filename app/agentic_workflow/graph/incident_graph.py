from functools import cache

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, StateGraph  # type: ignore

from app.agentic_workflow.agents.log_analyzer_agent import LogAnalyzerAgent
from app.agentic_workflow.agents.remediation_agent import RemediationAgent
from app.agentic_workflow.agents.severity_agent import SeverityAgent
from app.agentic_workflow.nodes.agent_node import AgentNode
from app.agentic_workflow.nodes.investigation_node import investigate
from app.agentic_workflow.nodes.root_cause_node import RootCauseNode
from app.agentic_workflow.state.incident_state import IncidentState


class IncidentGraphBuilder:
    def __init__(self):
        self._graph = StateGraph(IncidentState)
        self.log_analyzer_node = AgentNode(LogAnalyzerAgent(), "analyze_logs")
        self.root_cause_node = RootCauseNode()
        self.severity_node = AgentNode(SeverityAgent(), "analyze_severity")
        self.remediation_node = AgentNode(RemediationAgent(), "analyze_remediation")
        self._register_nodes()
        self._register_edges()

    async def _analyze_logs(self, state: IncidentState, config: RunnableConfig):
        extraction = await self.log_analyzer_node(state, config)
        return {
            **extraction,
            "investigation_route": "investigate"
            if extraction["requested_tools"]
            else "no_tools",
            "rejected_tools": [],
            "executed_tools": [],
            "tool_results": [],
            "evidence_ids": [],
        }

    def _register_nodes(self) -> None:
        self._graph.add_node("log_analyzer", self._analyze_logs)
        self._graph.add_node("investigate", investigate)
        self._graph.add_node("root_cause", self.root_cause_node)  # type: ignore
        self._graph.add_node("severity", self.severity_node)  # type: ignore
        self._graph.add_node("remediation", self.remediation_node)  # type: ignore

    def _register_edges(self) -> None:
        self._graph.set_entry_point("log_analyzer")
        self._graph.add_conditional_edges(
            "log_analyzer",
            lambda state: state["investigation_route"],
            {"no_tools": "root_cause", "investigate": "investigate"},
        )
        self._graph.add_edge("investigate", "root_cause")
        self._graph.add_edge("root_cause", "severity")
        self._graph.add_conditional_edges(
            "severity",
            lambda state: state["diagnosis_status"],
            {"diagnosed": "remediation", "insufficient_evidence": END},
        )
        self._graph.add_edge("remediation", END)

    def build(self):
        return self._graph.compile()  # type: ignore


@cache
def get_incident_graph():
    return IncidentGraphBuilder().build()
