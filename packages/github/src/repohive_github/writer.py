from __future__ import annotations

import difflib
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx
import structlog
from repohive_contracts.core import AgentName
from repohive_contracts.reports import (
    AgentReportBase,
    BuildReport,
    BumpDepsReport,
    FixReport,
    PlanReport,
    RebaseReport,
    ReviewReport,
    TriageReport,
)
from repohive_policy.content import sanitize_output
from repohive_policy.gates import AutoMergeGate, MergeEvidence, check_scope, enabled, safe_path
from repohive_policy.loader import BaseConfiguration, commit_sha, load_configuration

from ._push import push_rebased_commit
from .reader import GitHubBaseReader

REPORTS = {
    "triage": TriageReport,
    "fix": FixReport,
    "review": ReviewReport,
    "rebase": RebaseReport,
    "bump_deps": BumpDepsReport,
    "plan": PlanReport,
    "build": BuildReport,
}
SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|(?:github_pat_|gh[pousr]_|sk_live_|sk-proj-)[\w-]{12,}|AKIA[0-9A-Z]{16}|(?im:^\s*(?:api[_-]?key|secret|password|access_token)\s*[:=]\s*[\"']?[\w/+.-]{12,})"
)


def scan(text: str) -> None:
    if SECRET.search(text):
        raise PermissionError("Possible secret in proposed write")


GITHUB_TITLE_LIMIT = 256


def pr_title(value: str) -> str:
    """GitHub rejects pull request titles longer than 256 characters with 422.

    Agent summaries are free-form and routinely exceed that, so use the first
    line and shorten it on a word boundary. The full summary stays in the body.
    """
    first = next((line.strip() for line in value.splitlines() if line.strip()), "")
    first = " ".join(first.split())
    if len(first) <= GITHUB_TITLE_LIMIT:
        return first or "RepoHive changes"
    cut = first[: GITHUB_TITLE_LIMIT - 1]
    if " " in cut[GITHUB_TITLE_LIMIT // 2 :]:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:.") + "…"


def _github_error_detail(response: httpx.Response) -> str:
    """Summarize a GitHub error body: its message plus any per-field errors."""
    try:
        data = response.json()
    except ValueError:
        return response.text[:300].strip()
    if not isinstance(data, dict):
        return response.text[:300].strip()
    parts = [str(data["message"])] if data.get("message") else []
    for err in data.get("errors") or []:
        if isinstance(err, dict):
            text = err.get("message") or " ".join(
                str(err[k]) for k in ("resource", "field", "code") if err.get(k)
            )
        else:
            text = str(err)
        if text:
            parts.append(str(text))
    return "; ".join(parts)[:500]


class GitHubWriteGate:
    """One instance per trusted run. Service callbacks check current opt-in and actor authority."""

    def __init__(
        self,
        reader: GitHubBaseReader,
        config: BaseConfiguration,
        agent: AgentName,
        report: AgentReportBase,
        run_id: UUID,
        authorized: Callable[[], Awaitable[bool]],
        *,
        task_scope: Sequence[str] = (),
    ) -> None:
        if config.base_sha != reader.base_sha:
            raise ValueError("Base configuration mismatch")
        self.reader, self.config, self.agent = reader, config, agent
        self.access, self.run_id, self.authorized = reader.access, run_id, authorized
        self.report = REPORTS[agent].model_validate(report.model_dump())
        self.task_scope = tuple(task_scope)
        self.branch = f"repohive/{agent}/{run_id}"
        self.log = structlog.get_logger().bind(run_id=str(run_id), repository=self.access.full_name)
        self._commit: str | None = None

    @classmethod
    async def from_base(
        cls,
        reader: GitHubBaseReader,
        agent: AgentName,
        report: AgentReportBase,
        run_id: UUID,
        authorized: Callable[[], Awaitable[bool]],
        *,
        task_scope: Sequence[str] = (),
    ) -> GitHubWriteGate:
        return cls(
            reader,
            await load_configuration(reader),
            agent,
            report,
            run_id,
            authorized,
            task_scope=task_scope,
        )

    def clean(self, value: str) -> str:
        scan(value)
        return sanitize_output(value, self.config.policy.mention_policy)

    async def _write(
        self,
        method: str,
        endpoint: str,
        permission: str,
        payload: dict | None = None,
        *,
        extra_permissions: dict[str, str] | None = None,
    ) -> Any:
        enabled(self.config.policy, self.agent)
        if not await self.authorized():
            raise PermissionError("Repository or actor authorization revoked")
        log = self.log.bind(method=method, endpoint=endpoint)
        log.info("github.write.attempt")
        response = await self.access.client.request(
            method,
            self.access.prefix + endpoint,
            json=payload,
            headers=await self.access.headers(**{**(extra_permissions or {}), permission: "write"}),
        )
        if response.status_code >= 400:
            # GitHub explains 422s (e.g. title too long, invalid base) in the body.
            log.warning(
                "github.write.response",
                status=response.status_code,
                body=response.text[:500],
            )
        else:
            log.info("github.write.response", status=response.status_code)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Surface GitHub's explanation (message and errors) in the run error.
            detail = _github_error_detail(response)
            if not detail:
                raise
            base_msg = exc.args[0] if exc.args else str(exc)
            raise httpx.HTTPStatusError(
                f"{base_msg}: GitHub says {detail}",
                request=exc.request,
                response=exc.response,
            ) from exc
        return response.json() if response.content else None

    async def commit_files(
        self, changes: Mapping[str, str | None], *, file_modes: Mapping[str, str] | None = None
    ) -> str:
        if self.agent not in {"fix", "build", "rebase", "bump_deps"}:
            raise PermissionError("Agent cannot commit")
        policy = self.config.policy
        check_scope(policy, self.agent, list(changes), 0, task_scope=self.task_scope)
        if getattr(self.report, "verification", "skipped") == "failed":
            raise PermissionError("Verification failed")
        message = self.clean(self.report.summary)
        entries = await self.reader.entries()
        tree, lines = [], 0
        for path, new in changes.items():
            old = await self.reader.read(safe_path(path))
            old_mode = entries.get(path, {}).get("mode", "100644")
            mode = (file_modes or {}).get(path, old_mode)
            if mode not in {"100644", "100755"}:
                raise PermissionError("Expected a regular file")
            if (old == new and mode == old_mode) or (
                new is not None and ("\x00" in new or len(new.encode()) > 2_000_000)
            ):
                raise ValueError("Expected a modified text file")
            # Git must never replace a file or symlink ancestor as an implicit side-effect.
            if any(
                entries.get(path[: m.start()], {}).get("type", "tree") != "tree"
                for m in re.finditer("/", path)
            ):
                raise PermissionError("Invalid tree ancestor")
            before, after = (
                (old or "").splitlines(keepends=True),
                (new or "").splitlines(keepends=True),
            )
            for tag, old_start, old_end, new_start, new_end in difflib.SequenceMatcher(
                None, before, after, autojunk=True
            ).get_opcodes():
                if tag != "equal":
                    lines += (old_end - old_start) + (new_end - new_start)
            node = {
                "path": path,
                "type": "blob",
                "mode": mode,
            }
            if new is None:
                node["sha"] = None
            else:
                scan(new)
                node["content"] = new
            tree.append(node)
        check_scope(
            self.config.policy, self.agent, list(changes), lines, task_scope=self.task_scope
        )
        base = await self.access.get(f"/git/commits/{self.reader.base_sha}")
        result = await self._write(
            "POST", "/git/trees", "contents", {"base_tree": base["tree"]["sha"], "tree": tree}
        )
        commit = await self._write(
            "POST",
            "/git/commits",
            "contents",
            {
                "message": message,
                "tree": result["sha"],
                "parents": [self.reader.base_sha],
            },
        )
        new_sha = commit_sha(commit["sha"])
        try:
            await self._write(
                "POST",
                "/git/refs",
                "contents",
                {"ref": f"refs/heads/{self.branch}", "sha": new_sha},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise
            # A retried workflow may have created the branch before recording its step.
            ref = await self.access.get("/git/ref/heads/" + self.branch)
            existing = await self.access.get("/git/commits/" + commit_sha(ref["object"]["sha"]))
            if (
                existing["tree"]["sha"] != result["sha"]
                or existing["message"] != message
                or [p["sha"] for p in existing["parents"]] != [self.reader.base_sha]
            ):
                raise PermissionError("Existing run branch has different contents") from exc
            new_sha = commit_sha(existing["sha"])
        self._commit = new_sha
        return self._commit

    async def open_pr(self, base: str, title: str, body: str) -> dict:
        head = await self.access.get("/git/ref/heads/" + self.branch)
        target = await self.access.get("/git/ref/heads/" + quote(base, safe=""))
        if head["object"]["sha"] != self._commit or target["object"]["sha"] != self.reader.base_sha:
            raise PermissionError("PR refs changed")
        try:
            return await self._write(
                "POST",
                "/pulls",
                "pull_requests",
                {
                    "head": self.branch,
                    "base": base,
                    "title": pr_title(self.clean(title)),
                    "body": self.clean(body),
                },
                # GitHub answers 422 "not all refs are readable" when the token
                # cannot read repository contents, so the head and base refs
                # must be readable by the token that opens the pull request.
                extra_permissions={"contents": "read"},
            )

        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise
            owner = self.access.full_name.split("/")[0]
            existing = await self.access.get(
                "/pulls",
                params={"head": f"{owner}:{self.branch}", "base": base, "state": "open"},
                pull_requests="read",
            )
            if len(existing) != 1 or existing[0]["head"]["sha"] != self._commit:
                raise
            return existing[0]

    async def update_rebased_pr(self, number: int, expected_head: str) -> str:
        if self.agent != "rebase" or self._commit is None:
            raise PermissionError("A validated rebase commit is required")
        expected_head = commit_sha(expected_head)
        pr = await self.access.get(f"/pulls/{number}", pull_requests="read")
        head = pr["head"]
        repo = await self.access.get("", metadata="read")
        if (
            pr["state"] != "open"
            or head["repo"]["id"] != self.access.repository_id
            or head["ref"] in {repo["default_branch"], pr["base"]["ref"]}
            or (await self.access.get("/branches/" + quote(pr["base"]["ref"], safe="")))["commit"][
                "sha"
            ]
            != self.reader.base_sha
            or head["sha"] != expected_head
        ):
            raise PermissionError("PR is ineligible or changed during rebase")
        enabled(self.config.policy, self.agent)
        if not await self.authorized():
            raise PermissionError("Repository or actor authorization revoked")
        token = await self.access.tokens.get(
            self.access.installation_id, self.access.repository_id, {"contents": "write"}
        )
        log = self.log.bind(method="git.push", pull_number=number, expected_head=expected_head)
        log.info("github.write.attempt")
        await push_rebased_commit(
            self.access.full_name,
            token.value,
            self.branch,
            head["ref"],
            self._commit,
            expected_head,
        )
        log.info("github.write.success", sha=self._commit)
        return head["ref"]

    async def update_pr(self, number: int, title: str, body: str) -> dict:
        return await self._write(
            "PATCH",
            f"/pulls/{number}",
            "pull_requests",
            {"title": pr_title(self.clean(title)), "body": self.clean(body)},
        )

    async def comment(self, number: int, body: str) -> dict:
        return await self._write(
            "POST", f"/issues/{number}/comments", "issues", {"body": self.clean(body)}
        )

    async def labels(
        self, number: int, *, add: Sequence[str] = (), remove: Sequence[str] = ()
    ) -> None:
        if add:
            await self._write(
                "POST",
                f"/issues/{number}/labels",
                "issues",
                {"labels": [self.clean(label) for label in add]},
            )
        for label in remove:
            await self._write(
                "DELETE", f"/issues/{number}/labels/{quote(self.clean(label), safe='')}", "issues"
            )

    async def review(self, number: int, head_sha: str) -> dict:
        report = self.report
        if not isinstance(report, ReviewReport):
            raise PermissionError("Review report required")
        endpoint = f"/pulls/{number}/reviews"
        body = self.clean(report.summary)
        comments = [
            {
                "path": safe_path(f.file),
                "line": f.line,
                "side": "RIGHT",
                "body": self.clean(f.message),
            }
            for f in report.findings
        ]
        try:
            return await self._write(
                "POST",
                endpoint,
                "pull_requests",
                {
                    "commit_id": commit_sha(head_sha),
                    "body": body,
                    "event": report.verdict.upper(),
                    "comments": comments,
                },
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise
            self.log.warning("github.review.rejected", detail=exc.response.text[:300])
        # GitHub rejects APPROVE/REQUEST_CHANGES on a pull request the app itself
        # opened, and rejects inline comments anchored outside the diff. Fall back
        # to a plain COMMENT review that still carries the verdict and findings.
        lines = [f"**Verdict:** {report.verdict}", "", body]
        if report.findings:
            lines += ["", "**Findings:**"]
            lines += [
                f"- `{safe_path(f.file)}:{f.line}` ({f.severity}): {self.clean(f.message)}"
                for f in report.findings
            ]
        return await self._write(
            "POST",
            endpoint,
            "pull_requests",
            {
                "commit_id": commit_sha(head_sha),
                "body": "\n".join(lines),
                "event": "COMMENT",
            },
        )

    async def merge(
        self, number: int, *, planned_head: str | None = None, expected_head: str | None = None
    ) -> dict:
        if isinstance(self.report, ReviewReport) and self.report.verdict != "approve":
            raise PermissionError("Agent review did not approve this merge")
        # planned_head comes from an approved plan run in the control plane.
        pr = await self.access.get(f"/pulls/{number}", pull_requests="read")
        head = commit_sha(pr["head"]["sha"])
        if expected_head is not None and head != expected_head:
            raise PermissionError("Reviewed head changed")
        if pr["base"]["sha"] != self.reader.base_sha or pr["draft"]:
            raise PermissionError("PR base changed or draft")
        files = await self.access.pages(f"/pulls/{number}/files", pull_requests="read")
        if len(files) != pr["changed_files"] or any("patch" not in f for f in files):
            raise PermissionError("Incomplete PR diff")
        paths, lines = [], 0
        for f in files:
            hunks = f["patch"].split("\n")
            additions = [line[1:] for line in hunks if line.startswith("+")]
            deletions = sum(line.startswith("-") for line in hunks)
            if len(additions) != f["additions"] or deletions != f["deletions"]:
                raise PermissionError("Truncated PR patch")
            scan("\n".join(additions))
            paths.append(f["filename"])
            if "previous_filename" in f:
                paths.append(f["previous_filename"])
            lines += f["additions"] + f["deletions"]
        runs = await self.access.pages(f"/commits/{head}/check-runs", "check_runs", checks="read")
        checks: dict[str, str] = {}
        for run in runs:
            name = run["name"]
            if checks.get(name, "success") == "success":
                checks[name] = (
                    (run["conclusion"] or "pending") if run["status"] == "completed" else "pending"
                )
        statuses = await self.access.pages(f"/commits/{head}/statuses", statuses="read")
        latest: dict[str, str] = {}
        for status in statuses:
            latest.setdefault(status["context"], status["state"])
        for name, state in latest.items():
            if checks.get(name, "success") == "success":
                checks[name] = state
        reviews = await self.access.pages(f"/pulls/{number}/reviews", pull_requests="read")
        decisions = {}
        for review in reviews:
            if review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                decisions[review["user"]["login"]] = review
        approved = False
        for login, review in decisions.items():
            if review["state"] == "CHANGES_REQUESTED":
                raise PermissionError("Outstanding changes requested")
            if (
                review["state"] == "APPROVED"
                and review["commit_id"] == head
                and login != pr["user"]["login"]
                and await self.access.can_push(login)
            ):
                approved = True
        evidence = MergeEvidence(
            head,
            head,
            approved,
            await self.access.can_push(pr["user"]["login"]),
            planned_head == head,
            tuple(paths),
            lines,
            checks,
        )
        AutoMergeGate.require(self.config.policy, self.agent, evidence)
        current = await self.access.get(f"/pulls/{number}", pull_requests="read")
        if current["base"]["sha"] != self.reader.base_sha or current["head"]["sha"] != head:
            raise PermissionError("PR changed during inspection")
        return await self._write("PUT", f"/pulls/{number}/merge", "contents", {"sha": head})
