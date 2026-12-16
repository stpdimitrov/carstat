"""Per-domain politeness in Redis, shared by every worker process.

- token bucket: at most `rate_per_min` job starts per domain per minute (bursts up to `burst`)
- concurrency cap: at most `max_concurrency` jobs on a domain at once, as leases that expire, so a
  crashed worker can't hold a slot forever
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

_BUCKET = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local cap = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local t = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(t[1]) or cap
local ts = tonumber(t[2]) or now
tokens = math.min(cap, tokens + math.max(0, now - ts) * rate)
local wait = 0
if tokens >= 1 then tokens = tokens - 1 else wait = math.ceil((1 - tokens) / rate * 1000) end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, 3600)
return wait
"""

_SEM_ACQUIRE = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
local lease = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) < limit then
  redis.call('ZADD', key, now + lease, ARGV[4])
  redis.call('EXPIRE', key, math.ceil(lease) + 60)
  return 1
end
return 0
"""


class LimitTimeout(Exception):
    def __init__(self, domain: str, retry_after_s: float) -> None:
        super().__init__(f"no slot for {domain} within limit wait")
        self.domain, self.retry_after_s = domain, retry_after_s


class DomainLimiter:
    def __init__(self, redis: Any, prefix: str = "carstat:limit") -> None:
        self.redis = redis
        self.prefix = prefix
        self._bucket = redis.register_script(_BUCKET)
        self._sem = redis.register_script(_SEM_ACQUIRE)

    async def take_token(self, domain: str, rate_per_min: int, burst: int | None = None) -> float:
        """0 if a token was taken, else seconds to wait before trying again."""
        rate = max(rate_per_min, 1) / 60.0
        cap = burst or max(1, min(rate_per_min, 5))
        wait_ms = await self._bucket(keys=[f"{self.prefix}:tb:{domain}"], args=[rate, cap, time.time()])
        return int(wait_ms) / 1000.0

    async def try_lease(self, domain: str, limit: int, token: str, lease_s: float) -> bool:
        ok = await self._sem(keys=[f"{self.prefix}:sem:{domain}"], args=[limit, time.time(), lease_s, token])
        return bool(int(ok))

    async def release(self, domain: str, token: str) -> None:
        await self.redis.zrem(f"{self.prefix}:sem:{domain}", token)

    async def in_use(self, domain: str) -> int:
        key = f"{self.prefix}:sem:{domain}"
        await self.redis.zremrangebyscore(key, "-inf", time.time())
        return int(await self.redis.zcard(key))

    @asynccontextmanager
    async def slot(
        self, domain: str, *, rate_per_min: int, max_concurrency: int, lease_s: float, max_wait_s: float
    ) -> AsyncIterator[None]:
        """Wait (up to max_wait_s) for a concurrency slot, then a rate token. Raises LimitTimeout."""
        token = uuid.uuid4().hex
        deadline = time.monotonic() + max_wait_s
        while not await self.try_lease(domain, max_concurrency, token, lease_s):
            if time.monotonic() >= deadline:
                raise LimitTimeout(domain, 10)
            await asyncio.sleep(0.5)
        try:
            while (wait := await self.take_token(domain, rate_per_min)) > 0:
                if time.monotonic() + wait > deadline:
                    raise LimitTimeout(domain, wait)
                await asyncio.sleep(wait)
            yield
        finally:
            await self.release(domain, token)
