"""Small, version-stable Temporal payload. Run details live in the tenant journal."""

from dataclasses import dataclass
from enum import IntEnum
from uuid import UUID


@dataclass(frozen=True)
class RunRef:
    tenant_id: UUID
    run_id: UUID


class JournalSeq(IntEnum):
    """Stable checkpoints. The agent's bounded per-turn journal follows CHECKOUT."""

    DISPATCH = 0
    BASE_POLICY = 1
    CHECKOUT = 2
    PROPOSAL = 100
    VERIFY = 101
    CLEANUP = 102
    WRITE = 103
