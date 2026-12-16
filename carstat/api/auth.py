"""API keys (sha256-hashed, shown once) + per-key rate limit (fixed 1-minute window in Redis)."""

from __future__ import annotations

import hashlib
import secrets
import time

from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.core.models import utcnow
from carstat.storage.models import ApiKey

KEY_PREFIX = "cst_"
header = APIKeyHeader(name="X-API-Key", auto_error=False)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def create_key(sessions: async_sessionmaker[AsyncSession], name: str, rate_per_min: int) -> tuple[ApiKey, str]:
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    async with sessions() as s, s.begin():
        row = ApiKey(name=name, key_hash=hash_key(key), rate_limit_per_min=rate_per_min, active=True)
        s.add(row)
        await s.flush()
    return row, key


async def current_key(request: Request, key: str | None = Security(header)) -> ApiKey | None:
    st = request.app.state.carstat
    if not st.settings.auth_required:
        return None
    if not key:
        raise HTTPException(401, "missing X-API-Key", headers={"WWW-Authenticate": "API-Key"})
    async with st.sessions() as s:
        row: ApiKey | None = await s.scalar(
            select(ApiKey).where(ApiKey.key_hash == hash_key(key), ApiKey.active.is_(True))
        )
    if row is None:
        raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "API-Key"})
    window = int(time.time() // 60)
    rk = f"carstat:rl:key:{row.id}:{window}"
    n = await st.redis.incr(rk)
    if n == 1:
        await st.redis.expire(rk, 70)
    request.state.rate = (row.rate_limit_per_min, max(0, row.rate_limit_per_min - int(n)))
    request.state.api_key_id = row.id
    if n > row.rate_limit_per_min:
        retry = 60 - int(time.time() % 60)
        raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(retry)})
    if n == 1:  # touch last_used at most once a minute
        async with st.sessions() as s, s.begin():
            k = await s.get(ApiKey, row.id)
            if k is not None:
                k.last_used_at = utcnow()
    return row


Auth = Depends(current_key)
