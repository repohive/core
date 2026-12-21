from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import ProviderKey, WorkspaceSettings


async def tenant_has_byok(s: AsyncSession) -> bool:
    """True when the current tenant has a usable bring-your-own LLM key.

    Keys can live in the billing ``provider_keys`` vault or, for workspaces configured
    through the setup UI, in the encrypted ``workspace_settings`` columns.
    """
    tid = s.info["tenant_id"]
    if await s.scalar(select(ProviderKey.id).where(ProviderKey.tenant_id == tid).limit(1)):
        return True
    # RepoHive is BYOK-only: any saved workspace key counts, regardless of the legacy
    # llm_mode column value (kept in the schema to avoid a live migration).
    ws = await s.get(WorkspaceSettings, tid)
    if ws is None:
        return False
    return bool(ws.openai_api_key_enc or ws.anthropic_api_key_enc or ws.openrouter_api_key_enc)
