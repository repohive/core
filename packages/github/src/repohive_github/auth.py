from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
import jwt
from repohive_contracts.checkout import CloneGrant


def app_jwt(app_id: str, private_key: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": str(app_id)}, private_key, algorithm="RS256"
    )


def verify_signature(secret: bytes, payload: bytes, signature: str | None) -> bool:
    expected = "sha256=" + hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return bool(
        secret and signature and signature.isascii() and hmac.compare_digest(expected, signature)
    )


@dataclass(frozen=True)
class InstallationToken:
    value: str = field(repr=False)
    expires_at: datetime
    repository_id: int
    permissions: tuple[tuple[str, str], ...]


class InstallationTokens:
    def __init__(self, client: httpx.AsyncClient, app_id: str, private_key: str) -> None:
        self.client, self.app_id, self._key = client, app_id, private_key
        self._cache: dict[tuple[int, int, tuple], InstallationToken] = {}
        self._lock = asyncio.Lock()

    async def get(
        self, installation_id: int, repository_id: int, permissions: dict[str, str]
    ) -> InstallationToken:
        if min(installation_id, repository_id) <= 0 or not permissions:
            raise ValueError("Explicit repository and permissions required")
        scope = tuple(sorted(permissions.items()))
        key = installation_id, repository_id, scope
        async with self._lock:
            token = self._cache.get(key)
            if token and token.expires_at > datetime.now(UTC) + timedelta(minutes=2):
                return token
            response = await self.client.post(
                f"/app/installations/{installation_id}/access_tokens",
                headers={"Authorization": f"Bearer {app_jwt(self.app_id, self._key)}"},
                json={"repository_ids": [repository_id], "permissions": permissions},
            )
            response.raise_for_status()
            data = response.json()
            token = InstallationToken(
                data["token"], datetime.fromisoformat(data["expires_at"]), repository_id, scope
            )
            self._cache[key] = token
            return token

    @asynccontextmanager
    async def clone_grant(
        self, installation_id: int, repository_id: int, full_name: str
    ) -> AsyncGenerator[CloneGrant, None]:
        # Clone grants are single-use. Revoke the underlying installation token even on failure.
        response = await self.client.post(
            f"/app/installations/{installation_id}/access_tokens",
            headers={"Authorization": f"Bearer {app_jwt(self.app_id, self._key)}"},
            json={"repository_ids": [repository_id], "permissions": {"contents": "read"}},
        )
        response.raise_for_status()
        data = response.json()
        try:
            yield CloneGrant(
                repository=full_name,
                token=data["token"],
                expires_at=min(
                    datetime.fromisoformat(data["expires_at"]),
                    datetime.now(UTC) + timedelta(minutes=5),
                ),
            )
        finally:
            revoked = await self.client.delete(
                "/installation/token", headers={"Authorization": "Bearer " + data["token"]}
            )
            revoked.raise_for_status()
