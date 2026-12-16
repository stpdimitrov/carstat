"""Thin async wrapper over api-anything's Python client (which talks to a Node `api-anything serve`).

The library is sync (stdlib HTTP); calls go through asyncio.to_thread. One server per process,
started lazily, or an existing one via CARSTAT_APIANYTHING_URL (the production setup: a sidecar).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from carstat.config import Settings

log = logging.getLogger("carstat.apianything")


class ApiAnythingUnavailable(RuntimeError):
    pass


class ApiAnything:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self._client: Any = None
        self._error: str | None = None
        self._lock = threading.Lock()

    def _ensure(self) -> Any:
        with self._lock:
            if self._client is not None:
                return self._client
            if self._error:
                raise ApiAnythingUnavailable(self._error)
            try:
                from api_anything import Client

                if self.s.apianything_url:
                    self._client = Client(
                        self.s.apianything_url,
                        token=self.s.apianything_token,
                        timeout=self.s.apianything_timeout_s,
                    )
                    self._client.health()
                else:
                    self._client = Client.start(timeout=self.s.apianything_timeout_s)
            except Exception as e:  # no node, npx failure, server down...
                self._error = f"{type(e).__name__}: {e}"[:400]
                log.warning("api-anything unavailable: %s", self._error)
                raise ApiAnythingUnavailable(self._error) from e
            return self._client

    async def _run(self, fn: str, *args: Any, **kwargs: Any) -> Any:
        def call() -> Any:
            return getattr(self._ensure(), fn)(*args, **kwargs)

        return await asyncio.to_thread(call)

    async def find(self, query: str) -> dict[str, Any]:
        return dict(await self._run("find", query))

    async def call(self, site: str, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return dict(await self._run("call", site, op, args or {}))

    async def learn(self, **learn_args: Any) -> dict[str, Any]:
        return dict(await self._run("learn", **learn_args))

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                finally:
                    self._client = None
