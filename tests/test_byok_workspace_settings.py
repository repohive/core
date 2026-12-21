from repohive_contracts import Plan
from repohive_db import Tenant, WorkspaceSettings, tenant_has_byok
from test_worker_workflow import setup_run


async def test_workspace_settings_key_counts_as_byok(platform):
    ref, acts, runner, complete = await setup_run(platform, byok=False)
    async with platform.app.state.db.tenant_session(ref.tenant_id) as s:
        assert await tenant_has_byok(s) is False
        ws = await s.get(WorkspaceSettings, ref.tenant_id) or WorkspaceSettings(
            tenant_id=ref.tenant_id
        )
        ws.llm_mode = "byok"
        ws.openai_api_key_enc = "v1:encrypted-fixture"
        s.add(ws)
        (await s.get(Tenant, ref.tenant_id)).plan = Plan.PRO
    await acts.fetch_base_policy(ref)
    async with platform.app.state.db.tenant_session(ref.tenant_id) as s:
        assert await tenant_has_byok(s) is True
        from repohive_contracts.workflow import JournalSeq
        from repohive_db import RunStep
        from sqlalchemy import select

        step = await s.scalar(
            select(RunStep).where(
                RunStep.run_id == ref.run_id, RunStep.seq == JournalSeq.BASE_POLICY
            )
        )
        assert step.output["byok"] is True


async def test_legacy_llm_mode_workspace_key_still_counts_as_byok(platform):
    ref, acts, runner, complete = await setup_run(platform, byok=False)
    async with platform.app.state.db.tenant_session(ref.tenant_id) as s:
        ws = await s.get(WorkspaceSettings, ref.tenant_id) or WorkspaceSettings(
            tenant_id=ref.tenant_id
        )
        ws.llm_mode = "managed"  # legacy value from before RepoHive became BYOK-only
        ws.openai_api_key_enc = "v1:encrypted-fixture"
        ws.anthropic_api_key_enc = None
        ws.openrouter_api_key_enc = None
        s.add(ws)
    async with platform.app.state.db.tenant_session(ref.tenant_id) as s:
        assert await tenant_has_byok(s) is True
