from __future__ import annotations

import math
import time
from collections import deque

from fastapi import HTTPException, Request


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter keyed by scope + IP / account."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}

    def _check_bucket(self, key: str, limit: int, window_seconds: int, now: float) -> int | None:
        bucket = self._hits.setdefault(key, deque())
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
            return retry_after
        bucket.append(now)
        return None

    def check(
        self,
        request: Request,
        *,
        scope: str,
        limit: int,
        window_seconds: int = 60,
        account_key: str | None = None,
    ) -> None:
        settings = request.app.state.settings
        if not getattr(settings, "rate_limit_enabled", True):
            return
        forwarded = request.headers.get("x-forwarded-for", "")
        ip = (
            forwarded.split(",")[0].strip()
            if forwarded
            else (request.client.host if request.client else "unknown")
        )
        now = time.monotonic()
        retry = self._check_bucket(f"{scope}:ip:{ip}", limit, window_seconds, now)
        if retry is not None:
            raise HTTPException(
                429,
                "Too many requests. Please try again later.",
                headers={"Retry-After": str(retry)},
            )
        if account_key:
            acct_retry = self._check_bucket(
                f"{scope}:acct:{account_key.strip().lower()}",
                max(5, limit // 2),
                window_seconds,
                now,
            )
            if acct_retry is not None:
                raise HTTPException(
                    429,
                    "Too many requests for this account. Please try again later.",
                    headers={"Retry-After": str(acct_retry)},
                )
