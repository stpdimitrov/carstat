import asyncio

import pytest

from carstat.workers.limiter import DomainLimiter, LimitTimeout


async def test_token_bucket_allows_burst_then_waits(redis):
    lim = DomainLimiter(redis)
    waits = [await lim.take_token("a.com", rate_per_min=60, burst=2) for _ in range(3)]
    assert waits[:2] == [0, 0] and 0 < waits[2] <= 1.0
    assert await lim.take_token("b.com", rate_per_min=60, burst=2) == 0  # per domain


async def test_concurrency_lease_and_release(redis):
    lim = DomainLimiter(redis)
    assert await lim.try_lease("a.com", 1, "t1", 30)
    assert not await lim.try_lease("a.com", 1, "t2", 30)
    await lim.release("a.com", "t1")
    assert await lim.try_lease("a.com", 1, "t2", 30)


async def test_expired_lease_frees_slot(redis):
    lim = DomainLimiter(redis)
    assert await lim.try_lease("a.com", 1, "crashed", 0.2)
    await asyncio.sleep(0.3)
    assert await lim.in_use("a.com") == 0
    assert await lim.try_lease("a.com", 1, "next", 30)


async def test_slot_caps_concurrency_and_releases(redis):
    lim = DomainLimiter(redis)
    peak = running = 0

    async def job():
        nonlocal peak, running
        async with lim.slot("a.com", rate_per_min=6000, max_concurrency=2, lease_s=30, max_wait_s=10):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.1)
            running -= 1

    await asyncio.gather(*(job() for _ in range(5)))
    assert peak == 2 and await lim.in_use("a.com") == 0


async def test_slot_times_out(redis):
    lim = DomainLimiter(redis)
    assert await lim.try_lease("a.com", 1, "holder", 30)
    with pytest.raises(LimitTimeout) as e:
        async with lim.slot("a.com", rate_per_min=60, max_concurrency=1, lease_s=30, max_wait_s=0.6):
            pass
    assert e.value.domain == "a.com" and e.value.retry_after_s > 0
