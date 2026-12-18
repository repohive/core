from __future__ import annotations

import json
import os
from collections.abc import Mapping
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr
from repohive_db.models import ProviderKey
from repohive_db.session import Database
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert


class ProviderKeyVault:
    """Tenant-bound envelope encryption. The worker supplies versioned wrapping keys from its secret store."""

    def __init__(
        self, db: Database, wrapping_keys: Mapping[str, bytes], active_version: str
    ) -> None:
        self.db = db
        self.keys = {version: AESGCM(key) for version, key in wrapping_keys.items()}
        if active_version not in self.keys:
            raise ValueError("Missing active wrapping key")
        self.version = active_version

    @staticmethod
    def _context(tenant_id: UUID, provider: str, version: str) -> bytes:
        return json.dumps([str(tenant_id), provider, version], separators=(",", ":")).encode()

    async def put(self, tenant_id: UUID, provider: str, secret: SecretStr) -> None:
        ctx = self._context(tenant_id, provider, self.version)
        data_key = AESGCM.generate_key(bit_length=256)
        wrap_nonce, value_nonce = os.urandom(12), os.urandom(12)
        wrapped = self.keys[self.version].encrypt(wrap_nonce, data_key, ctx)
        value = AESGCM(data_key).encrypt(value_nonce, secret.get_secret_value().encode(), ctx)
        ciphertext = wrap_nonce + wrapped + value_nonce + value
        async with self.db.tenant_session(tenant_id) as session:
            insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            fields = {"ciphertext": ciphertext, "key_version": self.version}
            await session.execute(
                insert(ProviderKey)
                .values(tenant_id=tenant_id, provider=provider, **fields)
                .on_conflict_do_update(index_elements=["tenant_id", "provider"], set_=fields)
            )

    async def resolve(self, tenant_id: UUID, provider: str) -> SecretStr | None:
        async with self.db.tenant_session(tenant_id) as session:
            row = await session.scalar(
                select(ProviderKey).where(
                    ProviderKey.tenant_id == tenant_id, ProviderKey.provider == provider
                )
            )
            if row is None:
                return None
            ctx = self._context(tenant_id, provider, row.key_version)
            data = row.ciphertext
            # 12-byte wrap nonce, 32-byte DEK + 16-byte tag, 12-byte value nonce, ciphertext.
            key = self.keys[row.key_version].decrypt(data[:12], data[12:60], ctx)
            return SecretStr(AESGCM(key).decrypt(data[60:72], data[72:], ctx).decode())
