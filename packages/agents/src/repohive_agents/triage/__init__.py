from __future__ import annotations

from repohive_contracts.reports import TriageReport

from ..definition import READ_ONLY_TOOLS, AgentDefinition, WriteAction


def write_plan(report: TriageReport, changed: bool, merge_enabled: bool) -> tuple[WriteAction, ...]:
    actions = [
        WriteAction("comment", {"body": report.summary}),
        WriteAction("add_labels", {"labels": report.labels}),
    ]
    if report.next_agent == "plan" or (
        report.next_agent == "fix" and report.classification == "bug"
    ):
        actions.append(WriteAction("handoff", {"agent": report.next_agent}))
    return tuple(actions)


AGENT = AgentDefinition(
    "triage",
    "Classify the issue, trace the relevant code, and distinguish observations from hypotheses. Recommend Fix only for a confirmed bug.",
    READ_ONLY_TOOLS,
    TriageReport,
    write_plan,
)
