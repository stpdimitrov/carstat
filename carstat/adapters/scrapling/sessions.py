"""Warm browser sessions per site, with persistent profiles.

Why: a one-shot StealthyFetcher launches a fresh browser with an empty profile for every page, so every
page on a Cloudflare site pays the browser start AND a full challenge solve. Keeping one session per site
open (bounded, LRU, idle-closed) skips the start; keeping its profile on disk keeps the clearance cookie,
so later pages, and later worker runs, usually skip the challenge too.

Profiles live in `<home>/browser-profiles/<site>/<slot>`. Chrome can't share a profile between
processes, so each process takes the first free slot (an flock on `<slot>.lock`).
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from carstat.config import Settings

log = logging.getLogger("carstat.browser")

_SAFE = re.compile(r"[^a-z0-9.-]+")
# Anything Scrapling's solver could act on: challenge pages (cType), Turnstile widgets, challenge iframes.
CF_HINT = re.compile(
    r"cType:\s*'|challenges\.cloudflare\.com|cf-turnstile|cf_turnstile|/cdn-cgi/challenge-platform", re.I
)


def _fast_solver_session(idle_ms: int = 5_000) -> type:
    """AsyncStealthySession whose Cloudflare solver returns at once on pages with no challenge markers, and
    whose network-idle waits end after `idle_ms`.

    Scrapling's solver polls ~5 s for a late Turnstile before giving up, on every page, even after the
    clearance cookie made the challenge go away. The solver runs after network idle, so a page with no
    marker in its HTML and no challenge iframe has nothing to solve. Marker pages get the full solver.
    """
    from scrapling.engines._browsers._stealth import __CF_PATTERN__ as cf_frame  # private, pinned 0.5.x
    from scrapling.engines.toolbelt.convertor import ResponseFactory
    from scrapling.fetchers import AsyncStealthySession

    class FastSolverSession(AsyncStealthySession):
        @staticmethod
        async def _wait_for_networkidle(page: Any, timeout: int | None = None) -> None:
            try:
                await page.wait_for_load_state("networkidle", timeout=min(timeout or idle_ms, idle_ms))
            except Exception:  # never idle: go on with the loaded DOM
                pass

        async def _cloudflare_solver(self, page: Any, _attempts: int = 0) -> None:
            if _attempts == 0 and page.frame(url=cf_frame) is None:
                html = await ResponseFactory._get_async_page_content(page)
                if not CF_HINT.search(html or ""):
                    return None
                log.info("cloudflare markers found: solving")
            await super()._cloudflare_solver(page, _attempts)
            return None

    return FastSolverSession


@dataclass
class _Entry:
    session: Any
    lock: IO[str]
    path: Path
    used: float = field(default_factory=time.monotonic)
    busy: int = 0


class BrowserSessions:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.root = settings.home / "browser-profiles"
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = asyncio.Lock()

    def _take_slot(self, site: str) -> tuple[Path, IO[str]]:
        base = self.root / (_SAFE.sub("_", site.lower())[:100] or "_")
        base.mkdir(parents=True, exist_ok=True)
        for slot in range(64):
            fh = open(base / f"{slot}.lock", "w")  # noqa: SIM115  # held open as the slot lock
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                continue
            fh.write(str(os.getpid()))
            fh.flush()
            return base / str(slot), fh
        raise RuntimeError(f"no free browser profile slot for {site}")

    async def _open(self, site: str) -> _Entry:
        path, lock = self._take_slot(site)
        kw: dict[str, Any] = {
            "headless": self.s.headless,
            "user_data_dir": str(path),
            "hide_canvas": True,
            "block_webrtc": True,
            "max_pages": max(2, self.s.browser_concurrency),
            "timeout": self.s.browser_timeout_ms,
        }
        if self.s.proxy:
            kw["proxy"] = self.s.proxy
        session = _fast_solver_session(self.s.network_idle_ms)(**kw)
        try:
            await session.start()
        except Exception:
            lock.close()
            raise
        log.info("browser session opened", extra={"site": site, "profile": str(path)})
        return _Entry(session, lock, path)

    async def _close(self, site: str, e: _Entry) -> None:
        try:
            await e.session.close()
        except Exception:  # pragma: no cover
            log.warning("browser session close failed", exc_info=True, extra={"site": site})
        finally:
            e.lock.close()
        log.info("browser session closed", extra={"site": site})

    async def _evict(self) -> None:
        now = time.monotonic()
        for site, e in list(self._entries.items()):
            if e.busy == 0 and now - e.used > self.s.browser_session_idle_s:
                del self._entries[site]
                await self._close(site, e)
        while len(self._entries) > self.s.browser_max_sessions:
            victim = next((k for k, v in self._entries.items() if v.busy == 0), None)
            if victim is None:
                break
            await self._close(victim, self._entries.pop(victim))

    async def fetch(self, site: str, url: str, **kw: Any) -> Any:
        async with self._lock:
            e = self._entries.get(site)
            if e is None:
                e = await self._open(site)
                self._entries[site] = e
            self._entries.move_to_end(site)
            e.busy += 1
            await self._evict()
        dropped = False
        try:
            return await e.session.fetch(url, **kw)
        except Exception:
            # a crashed browser must not poison the next jobs: drop it, reopen on next use
            async with self._lock:
                if self._entries.get(site) is e:
                    del self._entries[site]
                    dropped = True
                    await self._close(site, e)
            raise
        finally:
            if not dropped:
                e.busy -= 1
                e.used = time.monotonic()

    async def aclose(self) -> None:
        async with self._lock:
            while self._entries:
                site, e = self._entries.popitem()
                await self._close(site, e)
