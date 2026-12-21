import base64
import hashlib
import os
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _derive_aes_key(secret_key: str) -> bytes:
    return hashlib.sha256(secret_key.encode("utf-8")).digest()


def encrypt_secret(secret_key: str, tenant_id: UUID, field: str, plaintext: str) -> str:
    aes = AESGCM(_derive_aes_key(secret_key))
    nonce = os.urandom(12)
    aad = f"{tenant_id}:{field}".encode("utf-8")
    ct = aes.encrypt(nonce, plaintext.encode("utf-8"), aad)
    return "v1:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_secret(
    secret_key: str, tenant_id: UUID, field: str, ciphertext: str | None
) -> str | None:
    if not ciphertext:
        return None
    if not ciphertext.startswith("v1:"):
        return None
    raw = base64.urlsafe_b64decode(ciphertext[3:].encode("ascii"))
    nonce, ct = raw[:12], raw[12:]
    aes = AESGCM(_derive_aes_key(secret_key))
    aad = f"{tenant_id}:{field}".encode("utf-8")
    return aes.decrypt(nonce, ct, aad).decode("utf-8")
