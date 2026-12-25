from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from repohive_contracts.core import AgentName
from repohive_contracts.reports import AgentReportBase


@dataclass(frozen=True)
class WriteAction:
    kind: Literal[
        "comment",
        "add_labels",
        "handoff",
        "commit_files",
        "open_pr",
        "update_rebased_pr",
        "review",
        "evaluate_merge",
        "save_plan",
    ]
    values: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AgentDefinition[T: AgentReportBase]:
    name: AgentName
    system_prompt: str
    tools: tuple[str, ...]
    report: type[T]
    write_plan: Callable[[T, bool, bool], tuple[WriteAction, ...]]

    def finish(
        self, data: dict, changed: bool, verified: str, merge_enabled: bool
    ) -> tuple[T, tuple[WriteAction, ...]]:
        report = self.report.model_validate(data)
        return report, () if verified == "failed" else self.write_plan(
            report, changed, merge_enabled
        )


def writes_code(spec: AgentDefinition) -> bool:
    """Code-writing agents edit the checkout, so their result must pass repository verification."""
    return "write_file" in spec.tools


def patch_pr(
    report: AgentReportBase, changed: bool, merge_enabled: bool
) -> tuple[WriteAction, ...]:
    if not changed:
        return ()
    return (WriteAction("commit_files"), WriteAction("open_pr", {"title": report.summary}))
