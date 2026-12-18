from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import SecretStr

from .core import Contract


class CloneGrant(Contract):
    repository: str
    token: SecretStr
    expires_at: datetime
    permission: Literal["contents:read"] = "contents:read"
