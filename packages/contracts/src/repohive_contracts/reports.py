from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Literal, Self

from pydantic import Field, PositiveInt, model_validator

from .core import Contract

type VerificationStatus = Literal["passed", "failed", "skipped"]


class AgentReportBase(Contract):
    summary: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    actions: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)


class TriageReport(AgentReportBase):
    classification: Literal["bug", "feature", "question", "duplicate", "other"]
    repro_steps: list[str]
    root_cause: str | None
    labels: list[str]
    next_agent: Literal["fix", "plan"] | None = None


class FixReport(AgentReportBase):
    patch: str
    files_changed: list[str] = Field(max_length=15)
    verification: VerificationStatus
    risk_notes: list[str] = Field(default_factory=list)


class Finding(Contract):
    file: str
    line: PositiveInt
    message: str
    severity: Literal["info", "warning", "error"]


class ReviewReport(AgentReportBase):
    findings: list[Finding]
    verdict: Literal["approve", "comment", "request_changes"]


class RebaseReport(AgentReportBase):
    conflict_resolutions: list[str]
    verification: VerificationStatus


class Upgrade(Contract):
    package: str
    previous: str
    pinned_version: str


class BumpDepsReport(AgentReportBase):
    upgrades: list[Upgrade]
    breakages_fixed: list[str]
    changelog_notes: list[str]
    verification: VerificationStatus


class PlannedTask(Contract):
    key: str = Field(min_length=1)
    title: str
    file_scope: list[str] = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)


def validate_task_dependencies(graph: dict[str, list[str]]) -> None:
    if any(set(deps) - graph.keys() for deps in graph.values()):
        raise ValueError("Dependencies must refer to tasks on this plan")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError("Task dependencies must be acyclic") from exc


class PlanReport(AgentReportBase):
    tasks: list[PlannedTask] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        graph = {task.key: task.depends_on for task in self.tasks}
        if len(graph) != len(self.tasks):
            raise ValueError("Task keys must be unique")
        validate_task_dependencies(graph)
        return self


class BuildReport(FixReport):
    task_key: str
