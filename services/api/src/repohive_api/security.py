from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from repohive_db.secrets import decrypt_secret as decrypt_secret
from repohive_db.secrets import encrypt_secret as encrypt_secret

SESSION_COOKIE_NAME = "repohive_session"
SESSION_TTL_DAYS = 30
TOKEN_PREFIX = "rs_"


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return (
        "scrypt$"
        + base64.urlsafe_b64encode(salt).decode("ascii")
        + "$"
        + base64.urlsafe_b64encode(derived).decode("ascii")
    )


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    parts = stored.split("$")
    if len(parts) != 3:
        return False
    try:
        salt = base64.urlsafe_b64decode(parts[1].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[2].encode("ascii"))
    except ValueError:
        return False
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(derived, expected)


def mask_secret(plaintext: str | None, *, is_pem: bool = False) -> str | None:
    if not plaintext:
        return None
    trimmed = plaintext.strip()
    if is_pem or "BEGIN" in trimmed:
        first_line = trimmed.splitlines()[0][:36]
        return f"{first_line}... (configured)"
    if len(trimmed) <= 8:
        return "****"
    prefix = trimmed[:3]
    suffix = trimmed[-4:]
    return f"{prefix}...{suffix}"


def issue_session_token(tenant_id: UUID) -> tuple[str, str, datetime]:
    raw = f"{TOKEN_PREFIX}{tenant_id.hex}_{secrets.token_urlsafe(32)}"
    token_hash = hash_session_token(raw)
    expires_at = datetime.now(UTC) + timedelta(days=SESSION_TTL_DAYS)
    return raw, token_hash, expires_at


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_session_tenant(token: str) -> UUID | None:
    if not token.startswith(TOKEN_PREFIX):
        return None
    rest = token[len(TOKEN_PREFIX) :]
    if "_" not in rest:
        return None
    tenant_hex = rest.split("_", 1)[0]
    try:
        return UUID(hex=tenant_hex)
    except ValueError:
        return None


def sign_state(secret_key: str, payload: dict) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(secret_key.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_state(secret_key: str, state: str) -> dict | None:
    if not state.isascii() or "." not in state:
        return None
    body, sig = state.rsplit(".", 1)
    expected = hmac.new(
        secret_key.encode("utf-8"), body.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(body.encode("ascii")).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return None
