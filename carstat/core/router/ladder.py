"""Escalation ladder.

catalog -> learn -> http -> browser -> stealth -> needs_human

Rules
- Each rung runs at most once per request (no loops).
- A rung that doesn't apply (e.g. no URL for HTML routes) is SKIPPED.
- STEALTH runs only after a BLOCKED verdict, or when the site profile already says needs_stealth.
- A 404/410 ends the ladder: the page doesn't exist, a heavier rung would only fetch it again.
- HTTP NEEDS_JS -> BROWSER. HTTP BLOCKED -> STEALTH (a plain browser rarely beats a wall that already
  fired; Scrapling's browser is fingerprint-hardened either way, stealth adds the Cloudflare solver).
- Start at the profile's winning route; restart from the cheapest rung when a re-probe is due.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from datetime import timedelta

from carstat.adapters.base import Adapter
from carstat.core.models import (
    AdapterResult,
    Attempt,
    FetchRequest,
    FetchResult,
    JobStatus,
    Outcome,
    Route,
    utcnow,
)
from carstat.core.router.profiles import ProfileStore, SiteProfile

log = logging.getLogger("carstat.router")
SERVER_ERRORS = (500, 502, 504)  # the server failed the page itself (503 can be a challenge: not here)


class Router:
    def __init__(
        self,
        adapters: Sequence[Adapter],
        profiles: ProfileStore,
        reprobe_after: timedelta = timedelta(days=7),
    ) -> None:
        self.adapters = {a.route: a for a in adapters}
        self.profiles = profiles
        self.reprobe_after = reprobe_after

    def _profile_key(self, req: FetchRequest) -> str | None:
        return req.domain or (req.site if req.site else None)

    def _start(self, req: FetchRequest, profile: SiteProfile | None) -> tuple[Route, bool]:
        """Returns (first rung, is_probe)."""
        if req.start_route is not None:
            return req.start_route, req.start_route == Route.CATALOG
        if profile is None or profile.winning_route is None:
            return Route.CATALOG, True
        last = profile.last_probe_at
        if last is None or utcnow() - last > self.reprobe_after:
            return Route.CATALOG, True
        return profile.winning_route, False

    async def fetch(self, req: FetchRequest) -> FetchResult:
        key = self._profile_key(req)
        profile = await self.profiles.get(key) if key else None
        if key and profile is None:
            profile = SiteProfile(domain=key)
        start, is_probe = self._start(req, profile)

        attempts: list[Attempt] = []
        tried: set[Route] = set()
        blocked = bool(profile and profile.needs_stealth) or req.start_route == Route.STEALTH
        block_reason: str | None = None
        winner: tuple[Route, AdapterResult] | None = None
        last_res: AdapterResult | None = None
        saw_empty = False

        # Phase 1: from the start rung upward. Phase 2 (only when we started from memory and it all
        # failed): the cheaper rungs we skipped, once - the site may have dropped its protection.
        # Rungs above req.pool_max are not run here: the result says which rung to continue from
        # (status ESCALATE + next_route), so a light worker can hand the job to the browser pool.
        # Rungs above req.max_route (the caller's ceiling) never run: the ladder ends there.
        phases: list[tuple[Route, Route]] = [(start, Route.STEALTH)]
        if start > Route.CATALOG and req.start_route is None:
            phases.append((Route.CATALOG, Route(start - 1)))
        capped: Route | None = None
        gone = False  # the site answered 404/410: the page doesn't exist, no other rung will change that

        for first, last in phases:
            if winner or capped or gone:
                break
            route: Route | None = first
            while route is not None:
                nxt = Route(route + 1) if route < last else None
                if route in tried:
                    route = nxt
                    continue
                tried.add(route)
                adapter = self.adapters.get(route)

                if route == Route.STEALTH and not blocked:
                    attempts.append(Attempt(route=route, outcome=Outcome.SKIPPED, detail="no block detected"))
                    break
                if adapter is None:
                    attempts.append(Attempt(route=route, outcome=Outcome.SKIPPED, detail="adapter disabled"))
                    route = nxt
                    continue
                reason = adapter.skip_reason(req, profile)
                if reason:
                    attempts.append(Attempt(route=route, outcome=Outcome.SKIPPED, detail=reason))
                    route = nxt
                    continue

                if route > req.max_route:
                    attempts.append(Attempt(route=route, outcome=Outcome.SKIPPED, detail="above max_route"))
                    break
                if req.pool_max is not None and route > req.pool_max:
                    capped = route
                    attempts.append(Attempt(route=route, outcome=Outcome.SKIPPED, detail="above pool: escalate"))
                    break

                t0 = time.monotonic()
                try:
                    res = await adapter.run(req, profile)
                except Exception as e:  # adapters should not raise; never let one kill the job
                    log.exception("adapter %s crashed", route.label)
                    res = AdapterResult(outcome=Outcome.FAILED, detail=f"{type(e).__name__}: {e}")
                ms = int((time.monotonic() - t0) * 1000)
                if res.raw is not None:
                    last_res = res
                attempts.append(
                    Attempt(
                        route=route,
                        outcome=res.outcome,
                        detail=res.detail,
                        ms=ms,
                        status_code=res.status_code,
                    )
                )
                log.info("route=%s outcome=%s ms=%s detail=%s", route.label, res.outcome, ms, res.detail)

                if res.outcome == Outcome.OK:
                    winner = (route, res)
                    break
                if res.outcome == Outcome.EMPTY:
                    saw_empty = True
                    if res.status_code in (404, 410) and route >= Route.HTTP:
                        gone = True  # a browser (or stealth) would fetch the same missing page again
                        break
                    if res.status_code in SERVER_ERRORS and route >= Route.BROWSER:
                        gone = True  # a real browser got the server's own error: stealth would get it too
                        break
                if route == Route.STEALTH:
                    break
                if res.outcome == Outcome.BLOCKED and route >= Route.HTTP:
                    blocked, block_reason = True, res.detail
                    route = Route.STEALTH
                    continue
                if res.outcome == Outcome.NEEDS_JS and route == Route.HTTP:
                    route = Route.BROWSER
                    continue
                if route == Route.BROWSER and res.outcome == Outcome.EMPTY:
                    # A real browser saw an empty/suspicious page: treat as a soft block.
                    blocked, block_reason = True, res.detail
                    route = Route.STEALTH
                    continue
                route = nxt

        now = utcnow()
        if winner:
            wr, res = winner
            if profile is not None:
                profile.winning_route = wr
                profile.last_success_at = now
                profile.failure_count = 0
                if is_probe:
                    profile.last_probe_at = now
                if wr == Route.STEALTH:
                    profile.needs_stealth = True
                    profile.last_block_reason = block_reason or profile.last_block_reason
                elif is_probe:
                    # A cheaper route worked from scratch: the site no longer needs stealth.
                    profile.needs_stealth = False
                if res.meta.get("apianything"):
                    profile.apianything = res.meta["apianything"]
                if req.selectors:
                    profile.selectors = dict(req.selectors)
                await self.profiles.put(profile)
            return FetchResult(
                status=JobStatus.DONE,
                route=wr,
                domain=key,
                attempts=attempts,
                data=res.data,
                meta=res.meta
                | ({"final_url": res.final_url} if res.final_url else {})
                | ({"content_type": res.content_type} if res.content_type else {}),
                raw_size=len(res.raw) if res.raw else None,
                raw=res.raw,
            )

        if capped is not None:
            # Not a failure: the job continues on a pool allowed to run `capped`. Profile untouched.
            return FetchResult(
                status=JobStatus.ESCALATE,
                domain=key,
                attempts=attempts,
                next_route=capped,
                meta={"block_reason": block_reason} if block_reason else {},
            )

        if profile is not None and req.record_failure:
            profile.last_failure_at = now
            profile.failure_count += 1
            if block_reason:
                profile.needs_stealth = True
                profile.last_block_reason = block_reason
            # Forget the winning route so the next run probes from the bottom.
            profile.winning_route = None
            await self.profiles.put(profile)
        status = JobStatus.NO_DATA if saw_empty and not blocked else JobStatus.NEEDS_HUMAN
        ran = [a for a in attempts if a.outcome != Outcome.SKIPPED]
        if ran and ran[-1].status_code in (404, 410) and ran[-1].outcome == Outcome.EMPTY:
            status = JobStatus.NOT_FOUND  # the site itself says the page doesn't exist (even past a wall)
        # Keep the last page we actually saw, for debugging the hand-off (what did the wall look like?).
        return FetchResult(
            status=status,
            domain=key,
            attempts=attempts,
            meta={"final_url": last_res.final_url} if last_res and last_res.final_url else {},
            raw_size=len(last_res.raw) if last_res and last_res.raw else None,
            raw=last_res.raw if last_res else None,
        )
