"""Job-finished webhooks: POST JSON, 3 attempts with backoff. Never raises."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

log = logging.getLogger("carstat.webhooks")


async def send(url: str, payload: dict[str, Any], timeout_s: float = 10, attempts: int = 3) -> dict[str, Any]:
    last = ""
    for i in range(attempts):
        try:
            async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=False) as c:
                r = await c.post(url, json=payload, headers={"User-Agent": "carstat-webhook/1"})
            if r.status_code < 300:
                return {"ok": True, "status": r.status_code, "attempts": i + 1}
            last = f"http {r.status_code}"
            if 400 <= r.status_code < 500 and r.status_code != 429:
                break
        except httpx.HTTPError as e:
            last = f"{type(e).__name__}: {e}"
        await asyncio.sleep(2**i)
    log.warning("webhook %s failed: %s", url, last)
    return {"ok": False, "error": last[:300], "attempts": i + 1}
