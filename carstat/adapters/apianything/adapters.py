"""CATALOG and LEARN rungs."""

from __future__ import annotations

from typing import Any

from carstat.adapters.apianything.client import ApiAnything, ApiAnythingUnavailable
from carstat.adapters.apianything.matching import candidates
from carstat.core.models import AdapterResult, FetchRequest, Outcome, Route
from carstat.core.router.profiles import SiteProfile
from carstat.extract.api_rows import api_rows, describe

MAX_CANDIDATES = 3


def _is_empty(data: Any) -> bool:
    """No answer, or a list of entries with nothing in it (also one wrapped in an object: {"results": []})."""
    if data is None:
        return True
    if isinstance(data, (list, dict, str)) and len(data) == 0:
        return True
    return api_rows(data) == []


def _to_result(r: dict[str, Any], site: str, op: str, args: dict[str, Any]) -> AdapterResult:
    meta = {"apianything": {"site": site, "op": op}, "args": args, "tier": r.get("tier")}
    if r.get("ok"):
        data = r.get("data")
        if _is_empty(data):
            shape = "" if data is None else f" ({describe(data)})"
            return AdapterResult(outcome=Outcome.EMPTY, detail=f"{site}.{op}: no rows{shape}", data=data, meta=meta)
        return AdapterResult(outcome=Outcome.OK, detail=f"{site}.{op} tier={r.get('tier')}", data=data, meta=meta)
    klass = r.get("class")
    detail = f"{site}.{op}: {klass}: {r.get('reason') or ''}".strip()
    # api-anything's own 'blocked' is not a signal for Scrapling stealth: the HTML rungs decide that.
    return AdapterResult(outcome=Outcome.FAILED, detail=detail[:500], meta=meta | {"class": klass})


class CatalogAdapter:
    route = Route.CATALOG

    def __init__(self, aa: ApiAnything) -> None:
        self.aa = aa

    def skip_reason(self, req: FetchRequest, profile: SiteProfile | None) -> str | None:
        return None

    async def run(self, req: FetchRequest, profile: SiteProfile | None) -> AdapterResult:
        try:
            # Explicit op, or the op this site's profile remembers (only for the same query shape).
            if req.op and req.site:
                r = await self.aa.call(req.site, req.op, req.op_args)
                return _to_result(r, req.site, req.op, req.op_args or {})

            find_q = req.url or " ".join(x for x in [req.site, req.query] if x)
            found = await self.aa.find(find_q)
            if req.site and not req.url and not found.get("matches"):
                found = await self.aa.find(req.site)
            cands = candidates(found, query=req.query, domain=req.domain or req.site, url=req.url)
            if not cands:
                n = len(found.get("matches") or [])
                hint = " (site known; pass op+args or a learn spec)" if n and req.url else ""
                return AdapterResult(outcome=Outcome.SKIPPED, detail=f"no callable op in catalog{hint}")

            last: AdapterResult | None = None
            for c in cands[:MAX_CANDIDATES]:
                r = await self.aa.call(c.site, c.op, c.args)
                last = _to_result(r, c.site, c.op, c.args)
                if last.outcome == Outcome.OK:
                    return last
            assert last is not None
            return last
        except ApiAnythingUnavailable as e:
            return AdapterResult(outcome=Outcome.SKIPPED, detail=f"api-anything unavailable: {e}")
        except Exception as e:
            return AdapterResult(outcome=Outcome.FAILED, detail=f"{type(e).__name__}: {e}"[:500])


async def discover(aa: ApiAnything, query: str, limit: int) -> list[dict[str, Any]]:
    """Free-text query -> best callable op per candidate site: [{site, domain, op, args}]."""
    try:
        found = await aa.find(query)
    except ApiAnythingUnavailable:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in candidates(found, query=query, domain=None, url=None):
        if c.site in seen:
            continue
        seen.add(c.site)
        out.append({"site": c.site, "domain": c.domain, "op": c.op, "args": c.args})
        if len(out) >= limit:
            break
    return out


class LearnAdapter:
    route = Route.LEARN

    def __init__(self, aa: ApiAnything) -> None:
        self.aa = aa

    def skip_reason(self, req: FetchRequest, profile: SiteProfile | None) -> str | None:
        # learn_site needs a URL template + 3 real example values; it can't learn from a bare URL.
        return None if req.learn else "no learn spec (trigger template + 3 example arg sets)"

    async def run(self, req: FetchRequest, profile: SiteProfile | None) -> AdapterResult:
        assert req.learn
        spec = req.learn.model_dump(exclude_none=True)
        try:
            r = await self.aa.learn(**spec)
        except ApiAnythingUnavailable as e:
            return AdapterResult(outcome=Outcome.SKIPPED, detail=f"api-anything unavailable: {e}")
        except Exception as e:
            return AdapterResult(outcome=Outcome.FAILED, detail=f"{type(e).__name__}: {e}"[:500])
        site = str(r.get("site") or req.site or "")
        op = str(r.get("op") or req.learn.op or "")
        return _to_result(r, site, op, req.learn.args)
