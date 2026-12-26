from __future__ import annotations

from uuid import UUID, uuid4

import httpx
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter, WorkflowUnavailable
from repohive_api.settings import ApiSettings
from repohive_contracts import RunStatus
from repohive_contracts.workflow import JournalSeq
from repohive_db import AgentRun, Repository, RunStep, User, WriteActionReceipt
from sqlalchemy import func, select


class FakeAccess:
    def __init__(self, allowed: bool = True):
        self.allowed = allowed
        self.logins: list[str] = []

    async def can_push(self, login: str) -> bool:
        self.logins.append(login)
        return self.allowed


def _app(tmp_path, starter, access):
    return create_app(
        ApiSettings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/approvals.db",
            temporal_host=None,
            dashboard_url="http://localhost:3000",
            api_public_url="http://localhost:8000",
            self_hosted=False,
            repohive_env="development",
            seed_demo_data=True,
        ),
        ApiDependencies(workflow_starter=starter, repo_access=lambda i, r: access),
    )


async def _signup(client):
    resp = await client.post(
        "/api/v1/auth/signup",
        json={"email": "approver@repohive.dev", "password": "password1234", "name": "Approver"},
    )
    assert resp.status_code == 201, resp.text


async def _held_run(app, *, live: bool, github_login: str | None = "maintainer") -> tuple[UUID, str]:
    """Create a build run paused at the write approval gate (with workflow checkpoints)."""
    async with app.state.db.raw_session() as s:
        user = await s.scalar(select(User).where(User.email == "approver@repohive.dev"))
        user.github_login = github_login
        tid = user.default_tenant_id
    workflow_id = f"wf-held-{uuid4().hex[:8]}"
    async with app.state.db.tenant_session(tid) as s:
        repo = await s.scalar(select(Repository).where(Repository.tenant_id == tid))
        run = AgentRun(
            tenant_id=tid,
            repo_id=repo.id,
            workflow_id=workflow_id,
            agent="build",
            trigger="comment:/build",
            base_sha="d" * 40,
            status=RunStatus.VERIFYING,
            report={"summary": "Add retry budget", "verification": "passed"},
        )
        s.add(run)
        await s.flush()
        s.add_all(
            [
                RunStep(
                    tenant_id=tid,
                    run_id=run.id,
                    seq=JournalSeq.DISPATCH,
                    kind="dispatch",
                    input={},
                    output={"started": True},
                ),
                RunStep(
                    tenant_id=tid,
                    run_id=run.id,
                    seq=JournalSeq.BASE_POLICY,
                    kind="base_policy",
                    input={},
                    output={"require_approval": True},
                ),
                RunStep(
                    tenant_id=tid,
                    run_id=run.id,
                    seq=JournalSeq.VERIFY,
                    kind="verify",
                    input={},
                    output={"status": "passed"},
                ),
            ]
        )
        run_id = run.id
    if live:
        app.state.starter.runs[workflow_id] = object()
    return run_id, workflow_id


async def _run_state(app, run_id):
    async with app.state.db.raw_session() as s:
        run = await s.get(AgentRun, run_id)
        receipts = await s.scalar(
            select(func.count())
            .select_from(WriteActionReceipt)
            .where(WriteActionReceipt.run_id == run_id)
        )
        policy = await s.scalar(
            select(RunStep).where(
                RunStep.run_id == run_id, RunStep.seq == JournalSeq.BASE_POLICY
            )
        )
        return run.status, run.finished_at, receipts, dict(run.report or {}), dict(policy.output)


def _client(app):
    return httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app))


async def test_console_approval_signals_paused_workflow(tmp_path):
    starter, access = MemoryStarter(), FakeAccess()
    app = _app(tmp_path, starter, access)
    async with app.router.lifespan_context(app), _client(app) as client:
        await _signup(client)
        run_id, workflow_id = await _held_run(app, live=True)

        queue = (await client.get("/api/v1/approvals")).json()
        assert any(i["run_id"] == str(run_id) and i["decision"] == "pending" for i in queue)

        resp = await client.post(
            f"/api/v1/approvals/{run_id}/decision",
            json={"decision": "approve", "note": "Ship"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["decision"] == "approved"
        # The workflow resumes and finishes the run itself; the API must not finish it.
        assert body["status"] == "VERIFYING"
        assert starter.approvals == {workflow_id: "maintainer"}
        assert access.logins == ["maintainer"]

        status, finished_at, receipts, report, policy = await _run_state(app, run_id)
        assert status == RunStatus.VERIFYING
        assert finished_at is None
        assert receipts == 0
        assert "decision" not in report  # agent reports forbid extra keys
        assert policy["console_decision"] == "approved"
        assert policy["console_approver"] == "maintainer"

        queue = (await client.get("/api/v1/approvals")).json()
        assert next(i for i in queue if i["run_id"] == str(run_id))["decision"] == "approved"

        again = await client.post(
            f"/api/v1/approvals/{run_id}/decision", json={"decision": "reject"}
        )
        assert again.status_code == 409


async def test_console_rejection_cancels_paused_workflow(tmp_path):
    starter = MemoryStarter()
    app = _app(tmp_path, starter, FakeAccess())
    async with app.router.lifespan_context(app), _client(app) as client:
        await _signup(client)
        run_id, workflow_id = await _held_run(app, live=True)

        resp = await client.post(
            f"/api/v1/approvals/{run_id}/decision",
            json={"decision": "reject", "note": "Not now"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["decision"] == "rejected"
        assert resp.json()["status"] == "CANCELED"
        assert workflow_id in starter.canceled
        assert starter.approvals == {}

        status, finished_at, receipts, _, policy = await _run_state(app, run_id)
        assert status == RunStatus.CANCELED
        assert finished_at is not None
        assert receipts == 0
        assert policy["console_decision"] == "rejected"


async def test_approval_requires_linked_maintainer(tmp_path):
    starter = MemoryStarter()
    app = _app(tmp_path, starter, FakeAccess(allowed=False))
    async with app.router.lifespan_context(app), _client(app) as client:
        await _signup(client)
        run_id, workflow_id = await _held_run(app, live=True, github_login=None)
        resp = await client.post(
            f"/api/v1/approvals/{run_id}/decision", json={"decision": "approve"}
        )
        assert resp.status_code == 403
        assert "no linked GitHub login" in resp.json()["detail"]
        assert "Sign in with the GitHub account" in resp.json()["detail"]

        async with app.state.db.raw_session() as s:
            user = await s.scalar(select(User).where(User.email == "approver@repohive.dev"))
            user.github_login = "outsider"
        resp = await client.post(
            f"/api/v1/approvals/{run_id}/decision", json={"decision": "approve"}
        )
        assert resp.status_code == 403
        assert "@outsider does not have write access" in resp.json()["detail"]
        assert starter.approvals == {}
        status, _, _, _, policy = await _run_state(app, run_id)
        assert status == RunStatus.VERIFYING
        assert "console_decision" not in policy
        assert workflow_id in starter.runs


async def test_held_run_without_live_workflow_conflicts(tmp_path):
    starter = MemoryStarter()
    app = _app(tmp_path, starter, FakeAccess())
    async with app.router.lifespan_context(app), _client(app) as client:
        await _signup(client)
        run_id, _ = await _held_run(app, live=False)
        for decision in ("approve", "reject"):
            resp = await client.post(
                f"/api/v1/approvals/{run_id}/decision", json={"decision": decision}
            )
            assert resp.status_code == 409, resp.text
            assert resp.json()["detail"] == "No paused workflow is waiting for this run"
        status, finished_at, receipts, _, _ = await _run_state(app, run_id)
        assert status == RunStatus.VERIFYING
        assert finished_at is None
        assert receipts == 0


async def test_workflow_service_unavailable_records_nothing(tmp_path):
    class DownStarter(MemoryStarter):
        async def approve(self, workflow_id, login):
            raise WorkflowUnavailable(workflow_id)

        async def cancel(self, workflow_id):
            raise WorkflowUnavailable(workflow_id)

    starter = DownStarter()
    app = _app(tmp_path, starter, FakeAccess())
    async with app.router.lifespan_context(app), _client(app) as client:
        await _signup(client)
        run_id, _ = await _held_run(app, live=True)
        resp = await client.post(
            f"/api/v1/approvals/{run_id}/decision", json={"decision": "approve"}
        )
        assert resp.status_code == 503
        status, _, _, _, policy = await _run_state(app, run_id)
        assert status == RunStatus.VERIFYING
        assert "console_decision" not in policy


async def test_run_not_at_approval_gate_conflicts(tmp_path):
    starter = MemoryStarter()
    app = _app(tmp_path, starter, FakeAccess())
    async with app.router.lifespan_context(app), _client(app) as client:
        await _signup(client)
        run_id, workflow_id = await _held_run(app, live=True)
        async with app.state.db.raw_session() as s:
            run = await s.get(AgentRun, run_id)
            run.status = RunStatus.DONE
        resp = await client.post(
            f"/api/v1/approvals/{run_id}/decision", json={"decision": "approve"}
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == "This run is not waiting for approval"
        assert starter.approvals == {}

        missing = await client.post(
            f"/api/v1/approvals/{uuid4()}/decision", json={"decision": "approve"}
        )
        assert missing.status_code == 404


async def test_demo_record_without_workflow_keeps_local_decision(tmp_path):
    starter = MemoryStarter()
    app = _app(tmp_path, starter, FakeAccess())
    async with app.router.lifespan_context(app), _client(app) as client:
        await _signup(client)
        pending = [
            a for a in (await client.get("/api/v1/approvals")).json() if a["decision"] == "pending"
        ]
        assert pending
        resp = await client.post(
            f"/api/v1/approvals/{pending[0]['run_id']}/decision", json={"decision": "approve"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "DONE"
        assert starter.approvals == {}
