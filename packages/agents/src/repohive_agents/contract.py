from __future__ import annotations

import re
from typing import Literal

from pydantic import Field
from repohive_contracts.core import AgentName, Contract
from repohive_policy.loader import BaseConfiguration


class AcceptanceCriterion(Contract):
    id: str
    description: str
    required: bool = True
    source: Literal["issue", "task", "policy"] = "issue"


class TaskContract(Contract):
    agent: AgentName
    objective: str
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    verify_commands: list[str] = Field(default_factory=list)
    requires_substantive_diff: bool = True
    file_scope: list[str] = Field(default_factory=list)

    def to_prompt(self) -> str:
        lines = [
            "## Task Contract",
            f"Objective: {self.objective}",
        ]
        if self.file_scope:
            lines.append("Allowed file scope: " + ", ".join(self.file_scope))
        if self.verify_commands:
            lines.append("Repository verify commands: " + " && ".join(self.verify_commands))
        if self.acceptance_criteria:
            lines.append(
                "Acceptance criteria (you MUST provide observed evidence for each when calling finish):"
            )
            for c in self.acceptance_criteria:
                tag = "required" if c.required else "optional"
                lines.append(f"- [{c.id}] ({tag}) {c.description}")
        return "\n".join(lines)


_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)]|-\s*\[[ xX]\])\s+(.+)$")
_CONSTRAINT_KEYWORDS = (
    "must ",
    "should ",
    "under ",
    "below ",
    "at most",
    "less than",
    "< ",
    "<=",
    "unchanged",
    "keep ",
    "do not ",
    "don't ",
    "add a test",
    "add test",
    "regression test",
    "assert",
    "hosted",
    "loader",
    "bundle",
    "chars",
    "bytes",
    "passes",
    "pass ",
)


def _extract_issue_criteria(request: str, max_items: int = 6) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        cleaned = re.sub(r"\s+", " ", text).strip(" -*•\t\r\n")
        if len(cleaned) < 8 or len(cleaned) > 220:
            return
        # Skip markdown headers, URLs-only, or raw command invocations like "/fix"
        if cleaned.startswith(("#", "http://", "https://", "/")):
            return
        key = cleaned.lower()
        if key in seen:
            return
        seen.add(key)
        found.append(cleaned)

    for raw_line in request.splitlines():
        m = _BULLET_RE.match(raw_line)
        if m:
            _add(m.group(1))
            if len(found) >= max_items:
                return found

    # Fallback: scan sentences for concrete requirement signals if few/no bullets found.
    if len(found) < 3:
        for sentence in re.split(r"(?<=[.!?;])\s+|\n+", request):
            low = sentence.lower()
            if any(kw in low for kw in _CONSTRAINT_KEYWORDS):
                _add(sentence)
                if len(found) >= max_items:
                    break
    return found


def build_task_contract(
    agent: AgentName,
    request: str,
    config: BaseConfiguration,
    *,
    task_key: str | None = None,
    file_scope: tuple[str, ...] = (),
) -> TaskContract:
    """Derive a deterministic, checkable TaskContract for a code-changing run."""
    non_empty_lines = [line.strip() for line in request.splitlines() if line.strip()]
    objective = (non_empty_lines[0] if non_empty_lines else f"Complete {agent} request")[:240]
    if task_key:
        objective = f"[{task_key}] {objective}"[:240]

    criteria: list[AcceptanceCriterion] = []
    requires_diff = agent in {"fix", "build", "bump_deps", "rebase"}
    if requires_diff:
        criteria.append(
            AcceptanceCriterion(
                id="C-DIFF",
                description=(
                    "Produce a non-empty, substantive code diff within policy scope "
                    "(not empty or comments/whitespace-only)."
                ),
                required=True,
                source="policy",
            )
        )

    verify_cmds = list(config.policy.verify.commands)
    if verify_cmds:
        criteria.append(
            AcceptanceCriterion(
                id="C-VERIFY",
                description=(
                    "Repository verification passes on the modified tree: "
                    + " && ".join(verify_cmds)
                ),
                required=True,
                source="policy",
            )
        )

    extracted = _extract_issue_criteria(request)
    source_kind: Literal["issue", "task", "policy"] = "task" if task_key else "issue"
    for idx, desc in enumerate(extracted, start=1):
        criteria.append(
            AcceptanceCriterion(
                id=f"C-{idx}",
                description=desc,
                required=True,
                source=source_kind,
            )
        )

    return TaskContract(
        agent=agent,
        objective=objective,
        acceptance_criteria=criteria,
        verify_commands=verify_cmds,
        requires_substantive_diff=requires_diff,
        file_scope=list(file_scope),
    )
