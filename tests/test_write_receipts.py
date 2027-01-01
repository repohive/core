"""Rollback receipts recorded by the worker for successful GitHub writes."""

import httpx
from conftest import BASE, HEAD
from repohive_contracts import Plan
from repohive_db import RunStep, Tenant, WriteActionReceipt
from repohive_worker.activities import AgentActivities
from sqlalchemy import func, select
from test_worker_workflow import setup_run

COMMIT = "c" * 40
MERGE = "d" * 40


def github_writes(platform, monkeypatch=None, *, fail_open_pr=False):
    platform.github.fail_open_pr = fail_open_pr


async def receipts_for(platform, run_id):
    db = platform.app.state.db
    async with db.raw_session() as s:
        rows = (
            await s.scalars(select(WriteActionReceipt).where(WriteActionReceipt.run_id == run_id))
        ).all()
        return rows


async def run_until_write(platform, agent):
    ref, acts, runner, _ = await setup_run(platform, agent=agent)
    await acts.fetch_base_policy(ref)
    await acts.provision_sandbox_and_clone(ref)
    await acts.run_agent_loop(ref)
    await acts.run_verify_commands(ref)
    await acts.cleanup_sandbox(ref)
    return ref, acts


async def set_proposal_changes(platform, ref, changes):
    db = platform.app.state.db
    async with db.tenant_session(ref.tenant_id) as s:
        step = await s.scalar(
            select(RunStep).where(RunStep.run_id == ref.run_id, RunStep.seq == 100)
        )
        step.output = {**step.output, "changes": changes, "file_modes": {}}


async def test_fix_run_opening_pr_records_rollback_receipt(platform, monkeypatch):
    github_writes(platform, monkeypatch)
    ref, acts = await run_until_write(platform, "fix")
    await set_proposal_changes(platform, ref, {"src/main.py": "print('fixed')\n"})
    await acts.execute_write_gate(ref)
    write_paths = [p for p, _ in platform.github.writes]
    assert "/pulls" in write_paths

    rows = await receipts_for(platform, ref.run_id)
    assert len(rows) == 1
    receipt = rows[0]
    assert receipt.action_type == "pr_opened"
    assert receipt.pr_number == 17
    assert receipt.branch_name == f"repohive/fix/{ref.run_id}"
    assert receipt.base_sha == BASE
    assert receipt.head_sha == COMMIT
    assert receipt.merge_commit_sha is None
    assert receipt.status == "active"
    assert receipt.repo_full_name == "acme/project"
    assert receipt.tenant_id == ref.tenant_id

    listed = (await platform.client.get("/api/v1/rollbacks")).json()
    mine = [r for r in listed if r["run_id"] == str(ref.run_id)]
    assert len(mine) == 1 and mine[0]["action_type"] == "pr_opened"

    # Re-delivery of a completed write does not duplicate the receipt.
    await acts.execute_write_gate(ref)
    assert len(await receipts_for(platform, ref.run_id)) == 1

    async with platform.app.state.db.tenant_session(ref.tenant_id) as s:
        (await s.get(Tenant, ref.tenant_id)).plan = Plan.PRO
    done = await platform.client.post(
        f"/api/v1/rollbacks/{mine[0]['id']}/execute", json={"reason": "Bad fix"}
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "rolled_back"
    assert done.json()["rollback_reason"] == "Bad fix"
    again = await platform.client.post(f"/api/v1/rollbacks/{mine[0]['id']}/execute", json={})
    assert again.status_code == 409


async def test_failed_pr_creation_records_no_receipt(platform, monkeypatch):
    github_writes(platform, monkeypatch, fail_open_pr=True)
    ref, acts = await run_until_write(platform, "fix")
    await set_proposal_changes(platform, ref, {"src/main.py": "print('fixed')\n"})
    try:
        await acts.execute_write_gate(ref)
    except httpx.HTTPStatusError:
        pass
    else:
        raise AssertionError("open_pr failure should propagate")
    assert await receipts_for(platform, ref.run_id) == []


async def test_read_only_triage_records_no_receipt(platform):
    ref, acts = await run_until_write(platform, "triage")
    await acts.execute_write_gate(ref)
    assert platform.github.writes
    assert await receipts_for(platform, ref.run_id) == []


async def test_review_merge_records_merged_receipt(platform, monkeypatch):
    github_writes(platform, monkeypatch)
    platform.github.policy["agents"]["review"]["autoMerge"] = {"paths": ["**"]}
    platform.github.merge_path = "src/main.py"
    ref, acts = await run_until_write(platform, "review")
    await acts.execute_write_gate(ref)
    assert ("/pulls/3/merge", {"sha": HEAD}) in platform.github.writes
    rows = await receipts_for(platform, ref.run_id)
    assert [r.action_type for r in rows] == ["pr_merged"]
    assert rows[0].pr_number == 3
    assert rows[0].head_sha == HEAD
    assert rows[0].merge_commit_sha == MERGE
    assert rows[0].base_sha == BASE


async def test_blocked_merge_records_no_receipt(platform, monkeypatch):
    github_writes(platform, monkeypatch)
    platform.github.policy["agents"]["review"]["autoMerge"] = {"paths": ["**"]}
    platform.github.merge_path = ".agents/policy.json"
    ref, acts = await run_until_write(platform, "review")
    await acts.execute_write_gate(ref)
    assert not any(p == "/pulls/3/merge" for p, _ in platform.github.writes)
    assert await receipts_for(platform, ref.run_id) == []


async def test_receipt_recording_is_idempotent_per_run_action(platform):
    ref, acts = await run_until_write(platform, "triage")
    db = platform.app.state.db
    from repohive_db import AgentRun

    receipt = dict(
        action_type="commit_pushed", pr_number=None, branch_name="repohive/x", head_sha=COMMIT
    )
    for _ in range(2):
        async with db.tenant_session(ref.tenant_id) as s:
            run = await s.scalar(select(AgentRun).where(AgentRun.id == ref.run_id))
            await acts._record_receipts(s, ref, run, [receipt])
    async with db.raw_session() as s:
        count = await s.scalar(
            select(func.count())
            .select_from(WriteActionReceipt)
            .where(WriteActionReceipt.run_id == ref.run_id)
        )
    assert count == 1
    assert isinstance(acts, AgentActivities)


async def _opened_pr_receipt(platform):
    ref, acts = await run_until_write(platform, "fix")
    await set_proposal_changes(platform, ref, {"src/main.py": "print('fixed')\n"})
    await acts.execute_write_gate(ref)
    (receipt,) = await receipts_for(platform, ref.run_id)
    async with platform.app.state.db.tenant_session(ref.tenant_id) as s:
        (await s.get(Tenant, ref.tenant_id)).plan = Plan.PRO
    return ref, receipt


async def test_rollback_closes_pr_and_deletes_head_branch(platform):
    ref, receipt = await _opened_pr_receipt(platform)
    branch = receipt.branch_name
    assert branch in platform.github.branches
    done = await platform.client.post(f"/api/v1/rollbacks/{receipt.id}/execute", json={})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "rolled_back"
    assert done.json()["rollback_pr_url"] == "https://github.com/acme/project/pull/17"
    assert platform.github.pulls[17]["state"] == "closed"
    assert platform.github.deleted_branches == [branch]
    assert branch not in platform.github.branches
    assert ("PATCH", "/pulls/17") in platform.github.requests


async def test_rollback_is_idempotent_when_pr_closed_and_branch_gone(platform):
    ref, receipt = await _opened_pr_receipt(platform)
    platform.github.pulls[17]["state"] = "closed"
    platform.github.branches.discard(receipt.branch_name)
    done = await platform.client.post(f"/api/v1/rollbacks/{receipt.id}/execute", json={})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "rolled_back"
    assert ("PATCH", "/pulls/17") not in platform.github.requests


async def test_rollback_github_failure_leaves_receipt_active(platform):
    ref, receipt = await _opened_pr_receipt(platform)
    platform.github.fail_rollback = True
    failed = await platform.client.post(f"/api/v1/rollbacks/{receipt.id}/execute", json={})
    assert failed.status_code == 502, failed.text
    (row,) = await receipts_for(platform, ref.run_id)
    assert row.status == "active" and row.rolled_back_at is None
    assert receipt.branch_name in platform.github.branches


async def test_rollback_never_deletes_default_branch(platform):
    ref, receipt = await _opened_pr_receipt(platform)
    platform.github.pulls[17]["head"]["ref"] = "main"
    refused = await platform.client.post(f"/api/v1/rollbacks/{receipt.id}/execute", json={})
    assert refused.status_code == 409, refused.text
    assert platform.github.pulls[17]["state"] == "open"
    assert platform.github.deleted_branches == []
    (row,) = await receipts_for(platform, ref.run_id)
    assert row.status == "active"


async def test_rollback_of_merged_pr_receipt_is_not_faked(platform):
    github_writes(platform)
    platform.github.policy["agents"]["review"]["autoMerge"] = {"paths": ["**"]}
    platform.github.merge_path = "src/main.py"
    ref, acts = await run_until_write(platform, "review")
    await acts.execute_write_gate(ref)
    (receipt,) = await receipts_for(platform, ref.run_id)
    assert receipt.action_type == "pr_merged"
    async with platform.app.state.db.tenant_session(ref.tenant_id) as s:
        (await s.get(Tenant, ref.tenant_id)).plan = Plan.PRO
    resp = await platform.client.post(f"/api/v1/rollbacks/{receipt.id}/execute", json={})
    assert resp.status_code == 409, resp.text
    (row,) = await receipts_for(platform, ref.run_id)
    assert row.status == "active"
