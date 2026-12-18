"""Golden queries: saved site + query cases with what a good answer looks like, re-run nightly.

A case fails when the run is held by a check, ends without data, returns fewer/more items than expected,
or finds its listing by another route than the one recorded (the site changed). Nothing is stored.

    uv run carstat golden add mobile.example "acme 540 from 2020"   # runs once, records route + count
    uv run carstat golden run                                       # every case; exit 1 if any fails
Nightly (cron / launchd): `0 3 * * * cd ~/carstat && uv run carstat golden run --alert`
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from carstat.core.models import FetchRequest, FetchResult, JobStatus
from carstat.core.router import Router
from carstat.discovery import site_search
from carstat.discovery.query import Filters


class GoldenCase(BaseModel):
    name: str
    site: str
    query: str
    filters: Filters | None = None
    max_pages: int = Field(default=1, ge=0, description="pages to read (0 = all); 1 keeps nightly runs light")
    min_items: int = Field(default=1, ge=0)
    max_items: int | None = None
    route_key: str | None = None  # the route the case was recorded on; another route = the site changed


def load(path: Path) -> list[GoldenCase]:
    if not path.exists():
        return []
    return [GoldenCase.model_validate(c) for c in json.loads(path.read_text() or "[]")]


def save(path: Path, cases: list[GoldenCase]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps([c.model_dump(mode="json", exclude_none=True) for c in cases], indent=2) + "\n")
    tmp.replace(path)


def request(case: GoldenCase) -> FetchRequest:
    return FetchRequest(site=case.site, query=case.query, filters=case.filters, max_pages=case.max_pages)


def items_of(res: FetchResult) -> list[Any]:
    items = res.data.get("items") if isinstance(res.data, dict) else None
    return items if isinstance(items, list) else ([] if res.data is None else [res.data])


def evaluate(case: GoldenCase, res: FetchResult) -> dict[str, Any]:
    n = len(items_of(res))
    problems: list[str] = []
    if res.status == JobStatus.NEEDS_REVIEW:
        problems += (res.meta.get("review") or {}).get("reasons") or ["held for review"]
    elif res.status != JobStatus.DONE:
        problems.append(f"ended {res.status.value}: {res.meta.get('site_search') or ''}".strip(": "))
    else:
        if n < case.min_items:
            problems.append(f"{n} items, expected at least {case.min_items}")
        if case.max_items is not None and n > case.max_items:
            problems.append(f"{n} items, expected at most {case.max_items}")
    key = res.meta.get("route_key")
    if case.route_key and key and key != case.route_key:
        problems.append(f"route changed: {case.route_key} -> {key}")
    return {
        "name": case.name,
        "ok": not problems,
        "status": res.status.value,
        "items": n,
        "route_key": key,
        "problems": problems,
    }


async def run_case(router: Router, case: GoldenCase) -> dict[str, Any]:
    try:
        res, _url = await site_search.fetch(router, request(case))
    except Exception as e:  # one broken site must not stop the nightly run
        return {"name": case.name, "ok": False, "status": "error", "items": 0, "problems": [f"{type(e).__name__}: {e}"]}
    return evaluate(case, res)


def record(case: GoldenCase, res: FetchResult) -> GoldenCase:
    """A case from a good run: its route, and at least half its item count from now on."""
    if res.status != JobStatus.DONE:
        reasons = (res.meta.get("review") or {}).get("reasons") or [res.status.value]
        raise ValueError(f"the run did not pass ({'; '.join(reasons)}): approve or fix the site first")
    n = len(items_of(res))
    update: dict[str, Any] = {"route_key": res.meta.get("route_key")}
    if "min_items" not in case.model_fields_set:
        update["min_items"] = max(1, n // 2)
    return case.model_copy(update=update)
