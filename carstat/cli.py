"""carstat CLI.

carstat fetch https://example.com/page --select price=.price
carstat fetch "hacker news sqlite"          # free text -> api-anything catalog
carstat fetch sqlite --site hn.algolia.com
carstat profile example.com
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import click

from carstat.app import build_app
from carstat.config import get_settings
from carstat.core.models import FetchRequest, LearnSpec, Route
from carstat.core.router import JsonProfileStore

ROUTES = [r.label for r in Route]


def _kv(pairs: tuple[str, ...], what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in pairs:
        if "=" not in p:
            raise click.BadParameter(f"{what} must be name=value, got {p!r}")
        k, v = p.split("=", 1)
        out[k.strip()] = v
    return out


@click.group()
@click.option("-v", "--verbose", is_flag=True)
def main(verbose: bool) -> None:
    """Carstat: one router over api-anything and Scrapling."""
    from carstat.ops.logs import setup_logging

    s = get_settings()
    setup_logging("INFO" if verbose else s.log_level, json_logs=s.log_json)


@main.command()
@click.argument("target")
@click.option("--site", help="Domain or api-anything site name to restrict a query to.")
@click.option("-s", "--select", "selects", multiple=True, help="name=css selector (repeatable).")
@click.option("--wait-selector", help="Browser routes wait for this CSS selector.")
@click.option("--op", help="Explicit api-anything operation (with --site as the api-anything site name).")
@click.option("--arg", "args", multiple=True, help="name=value argument for --op (repeatable).")
@click.option("--learn", "learn_json", help='JSON LearnSpec: {"trigger":..,"args":..,"args2":..,"args3":..}.')
@click.option("--start", type=click.Choice(ROUTES), help="Force the first rung.")
@click.option("--max", "max_route", type=click.Choice(ROUTES), default="stealth", show_default=True)
@click.option("--pages", "max_pages", type=int, default=0, show_default=True, help="Listing pages; 0 = all.")
@click.option("--save-raw", type=click.Path(path_type=Path), help="Write the raw body to this file.")
@click.option("--schema", "schema_name", help="Normalize into this schema (default: auto-detect).")
@click.option("--no-db", is_flag=True, help="Don't touch Postgres: JSON route memory, nothing stored.")
@click.option("--full", is_flag=True, help="Print all data (default trims long lists).")
def fetch(
    target: str,
    site: str | None,
    selects: tuple[str, ...],
    wait_selector: str | None,
    op: str | None,
    args: tuple[str, ...],
    learn_json: str | None,
    start: str | None,
    max_route: str,
    max_pages: int,
    save_raw: Path | None,
    schema_name: str | None,
    no_db: bool,
    full: bool,
) -> None:
    """Fetch TARGET (a URL or a free-text query) through the router and print JSON."""
    from carstat.discovery.site_search import split_target

    url, guessed_site, query = split_target(target)  # "https://site.com/ blue lamp" = search that site
    req = FetchRequest(
        url=url,
        query=query,
        site=site or guessed_site,
        op=op,
        op_args=_kv(args, "--arg") or None,
        learn=LearnSpec.model_validate_json(learn_json) if learn_json else None,
        selectors=_kv(selects, "--select"),
        wait_selector=wait_selector,
        start_route=Route[start.upper()] if start else None,
        max_route=Route[max_route.upper()],
        max_pages=max_pages,
        schema=schema_name,
    )

    async def go() -> tuple[Any, dict[str, Any] | None]:
        async with build_app(use_db=not no_db) as app:
            if app.sessions is None:
                from carstat.discovery import site_search

                return (await site_search.fetch(app.router, req))[0], None
            from carstat.service import run_job

            o = await run_job(req, app.router, app.sessions)
            return o.result, {"job_id": o.job_id, **o.stats}

    res, stored = asyncio.run(go())
    if save_raw and res.raw:
        save_raw.write_bytes(res.raw)
    out = res.model_dump(mode="json")
    out["route"] = res.route.label if res.route else None
    for a in out["attempts"]:
        a["route"] = Route(a["route"]).label
    if not full:
        out["data"] = _trim(out["data"])
    if stored is not None:
        out["stored"] = stored
    click.echo(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    sys.exit(0 if res.status == "done" else 2)


@main.command()
@click.argument("domain")
def profile(domain: str) -> None:
    """Show the stored site profile for DOMAIN."""
    p = asyncio.run(JsonProfileStore(get_settings().profiles_file).get(domain))
    click.echo(p.model_dump_json(indent=2) if p else "null")


@main.group()
def db() -> None:
    """Database commands."""


@db.command("upgrade")
@click.option("--revision", default="head", show_default=True)
def db_upgrade(revision: str) -> None:
    """Apply Alembic migrations to CARSTAT_DATABASE_URL."""
    from carstat.storage.migrate import upgrade

    upgrade(get_settings().database_url, revision)
    click.echo(f"database at {revision}")


@main.command()
@click.option("--schema", "schema_name")
@click.option("--source")
@click.option("--limit", default=20, show_default=True)
def records(schema_name: str | None, source: str | None, limit: int) -> None:
    """Latest stored records (JSON)."""
    from carstat.service import latest_records
    from carstat.storage.db import make_engine, make_sessionmaker

    async def go() -> list[dict[str, Any]]:
        engine = make_engine(get_settings().database_url)
        try:
            return await latest_records(make_sessionmaker(engine), schema_name, source, limit)
        finally:
            await engine.dispose()

    click.echo(json.dumps(asyncio.run(go()), indent=2, ensure_ascii=False, default=str))


@main.command()
@click.argument("raw_id", type=int)
def renormalize(raw_id: int) -> None:
    """Re-run the normalizer on a stored raw response (no network)."""
    from carstat.service import renormalize_raw
    from carstat.storage.db import make_engine, make_sessionmaker

    async def go() -> dict[str, int]:
        engine = make_engine(get_settings().database_url)
        try:
            return await renormalize_raw(raw_id, make_sessionmaker(engine))
        finally:
            await engine.dispose()

    click.echo(json.dumps(asyncio.run(go())))


def _service_level() -> str:
    lvl = get_settings().log_level
    return "INFO" if lvl == "WARNING" else lvl  # services log job lifecycle at INFO by default


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True)
@click.option("--reload", is_flag=True)
def api(host: str, port: int, reload: bool) -> None:
    """Run the HTTP API (docs at /docs). Needs Postgres + Redis."""
    import uvicorn

    from carstat.ops.logs import setup_logging

    setup_logging(_service_level())
    uvicorn.run("carstat.api.main:create_app", factory=True, host=host, port=port, reload=reload, log_config=None)


@main.command()
@click.argument("pool", type=click.Choice(["light", "browser"]))
def worker(pool: str) -> None:
    """Run a worker pool: light (catalog/learn/HTTP) or browser (browser/stealth)."""
    from arq import run_worker

    from carstat.ops.logs import setup_logging
    from carstat.workers.settings import worker_settings

    setup_logging(_service_level())
    run_worker(worker_settings(pool))


@main.group()
def apikey() -> None:
    """Manage API keys."""


def _sessions_run(fn: Any) -> Any:
    from carstat.storage.db import make_engine, make_sessionmaker

    async def go() -> Any:
        engine = make_engine(get_settings().database_url)
        try:
            return await fn(make_sessionmaker(engine))
        finally:
            await engine.dispose()

    return asyncio.run(go())


@apikey.command("create")
@click.argument("name")
@click.option("--rate", default=None, type=int, help="requests per minute (default from settings)")
def apikey_create(name: str, rate: int | None) -> None:
    """Create a key. It is printed once; only its hash is stored."""
    from carstat.api.auth import create_key

    row, key = _sessions_run(lambda ss: create_key(ss, name, rate or get_settings().default_key_rate_per_min))
    click.echo(json.dumps({"id": row.id, "name": name, "rate_per_min": row.rate_limit_per_min, "key": key}))


@apikey.command("list")
def apikey_list() -> None:
    from sqlalchemy import select

    from carstat.storage.models import ApiKey

    async def q(ss: Any) -> list[dict[str, Any]]:
        async with ss() as s:
            return [
                {
                    "id": k.id,
                    "name": k.name,
                    "active": k.active,
                    "rate_per_min": k.rate_limit_per_min,
                    "last_used_at": k.last_used_at,
                }
                for k in (await s.scalars(select(ApiKey).order_by(ApiKey.id))).all()
            ]

    click.echo(json.dumps(_sessions_run(q), indent=2, default=str))


@apikey.command("revoke")
@click.argument("key_id", type=int)
def apikey_revoke(key_id: int) -> None:
    from carstat.storage.models import ApiKey

    async def q(ss: Any) -> bool:
        async with ss() as s, s.begin():
            k = await s.get(ApiKey, key_id)
            if k is None:
                return False
            k.active = False
            return True

    ok = _sessions_run(q)
    click.echo("revoked" if ok else "not found")
    sys.exit(0 if ok else 1)


# ---- recipe: set up a site once, then search it without a model ----------------------------------------


@main.group()
def recipe() -> None:
    """Site recipes: how one site is searched and read."""


@recipe.command("learn")
@click.argument("site")
@click.option("-q", "--query", "queries", multiple=True, help="A test search; give 3 different ones.")
@click.option("--steps", default=16, show_default=True, help="Most answers the model may give.")
def recipe_learn(site: str, queries: tuple[str, ...], steps: int) -> None:
    """Let the model set up SITE and keep the recipe if every test search passes on the live site.

    Without -q the standard searches are used, and the site also has to pass others the model never saw. That is what
    a search on a new site does by itself; this command tries again without waiting.
    The first query needs a year range that fills more than one page ("Skoda Octavia from 2018 to 2022").
    """
    from carstat.recipes.ai import AIError, make_ai
    from carstat.recipes.learn import Learned, learn
    from carstat.recipes.onboard import onboard, standard

    async def go() -> bool:
        s = get_settings()
        ai = make_ai(s)
        try:
            async with build_app(use_db=False) as app:
                if queries:
                    got = await learn(app.router, ai, site, queries, s.home, max_steps=steps)
                else:
                    done = await onboard(app.router, ai, site, standard(), s.home, max_steps=steps)
                    got = done.learned or Learned(site=site)
                    got.recipe, got.path, got.why, got.steps = done.recipe, done.path, done.why, done.steps
                    got.steps += [json.dumps(row, ensure_ascii=False) for row in done.rows]
        finally:
            await ai.aclose()
        for line in got.steps:
            click.echo(line)
        if got.recipe and not got.recipe.total:
            click.echo("less certain: the site shows no total, so missing entries can't be noticed")
        click.echo(f"saved {got.path}" if got.recipe else f"no recipe: {got.why}")
        return got.recipe is not None

    try:
        ok = asyncio.run(go())
    except AIError as e:
        raise click.ClickException(str(e)) from e
    sys.exit(0 if ok else 1)


# ---- review: held jobs (needs_review) -----------------------------------------------------------------


@main.group()
def review() -> None:
    """Jobs held by a check or a new site route: nothing was stored until you approve."""


@review.command("list")
@click.option("--limit", default=20, show_default=True)
def review_list(limit: int) -> None:
    from sqlalchemy import select

    from carstat.storage.models import Job

    async def q(ss: Any) -> list[dict[str, Any]]:
        async with ss() as s:
            rows = await s.scalars(
                select(Job).where(Job.status == "needs_review").order_by(Job.created_at.desc()).limit(limit)
            )
            return [
                {
                    "id": str(j.id),
                    "site": (j.request or {}).get("site") or j.domain,
                    "query": (j.request or {}).get("query"),
                    "reasons": ((j.stats or {}).get("review") or {}).get("reasons"),
                    "items": ((j.stats or {}).get("review") or {}).get("items"),
                    "sample": ((j.stats or {}).get("review") or {}).get("sample"),
                }
                for j in rows.all()
            ]

    click.echo(json.dumps(_sessions_run(q), indent=2, ensure_ascii=False, default=str))


@review.command("approve")
@click.argument("job_id")
@click.option(
    "--skip-check", "skip", multiple=True, type=click.Choice(["count", "match"]), help="Turn off for the site."
)
def review_approve(job_id: str, skip: tuple[str, ...]) -> None:
    """Store the held job's records and lock its route on the site."""
    from carstat.service import approve_job
    from carstat.storage.profiles import PgProfileStore

    out = _sessions_run(lambda ss: approve_job(job_id, PgProfileStore(ss), ss, skip_checks=list(skip)))
    click.echo(json.dumps(out, indent=2))


@review.command("reject")
@click.argument("job_id")
def review_reject(job_id: str) -> None:
    """Store nothing and make the site forget the route the job used."""
    from carstat.service import reject_job
    from carstat.storage.profiles import PgProfileStore

    click.echo(json.dumps(_sessions_run(lambda ss: reject_job(job_id, PgProfileStore(ss), ss)), indent=2))


# ---- golden queries ---------------------------------------------------------------------------------


def _golden_file(path: Path | None) -> Path:
    s = get_settings()
    return path or s.golden_file or s.home / "golden.json"


@main.group()
def golden() -> None:
    """Saved test queries per site, run nightly to catch a site change before it brings wrong data."""


@golden.command("add")
@click.argument("site")
@click.argument("query")
@click.option("--name", help="Case name (default: site + query).")
@click.option("--pages", "max_pages", type=int, default=1, show_default=True, help="Pages to read; 0 = all.")
@click.option("--min-items", type=int, help="Default: half of what this run finds.")
@click.option("--max-items", type=int)
@click.option("--file", "path", type=click.Path(path_type=Path), help="Default: <CARSTAT_HOME>/golden.json.")
@click.option("--no-db", is_flag=True, help="JSON route memory instead of Postgres.")
def golden_add(
    site: str,
    query: str,
    name: str | None,
    max_pages: int,
    min_items: int | None,
    max_items: int | None,
    path: Path | None,
    no_db: bool,
) -> None:
    """Run SITE + QUERY once; if it passes every check, save it as a golden case (route + expected count)."""
    from carstat.quality import golden as g

    fields: dict[str, Any] = {"name": name or f"{site} {query}", "site": site, "query": query, "max_pages": max_pages}
    if min_items is not None:
        fields["min_items"] = min_items
    if max_items is not None:
        fields["max_items"] = max_items
    case = g.GoldenCase(**fields)

    async def go() -> Any:
        async with build_app(use_db=not no_db) as app:
            from carstat.discovery import site_search

            return (await site_search.fetch(app.router, g.request(case)))[0]

    try:
        case = g.record(case, asyncio.run(go()))
    except ValueError as e:
        raise click.ClickException(str(e)) from None
    file = _golden_file(path)
    cases = [c for c in g.load(file) if c.name != case.name] + [case]
    g.save(file, cases)
    click.echo(json.dumps(case.model_dump(mode="json", exclude_none=True), indent=2, ensure_ascii=False))


@golden.command("list")
@click.option("--file", "path", type=click.Path(path_type=Path))
def golden_list(path: Path | None) -> None:
    from carstat.quality import golden as g

    cases = g.load(_golden_file(path))
    click.echo(json.dumps([c.model_dump(mode="json", exclude_none=True) for c in cases], indent=2, ensure_ascii=False))


@golden.command("run")
@click.argument("names", nargs=-1)
@click.option("--file", "path", type=click.Path(path_type=Path))
@click.option("--no-db", is_flag=True, help="JSON route memory instead of Postgres.")
@click.option("--alert", is_flag=True, help="Send failures to the alert webhook / email (CARSTAT_ALERT_*).")
def golden_run(names: tuple[str, ...], path: Path | None, no_db: bool, alert: bool) -> None:
    """Run every golden case (or NAMES). Exit 1 if any fails."""
    from carstat.quality import golden as g

    cases = [c for c in g.load(_golden_file(path)) if not names or c.name in names]
    if not cases:
        raise click.ClickException(f"no golden cases in {_golden_file(path)}: add one with `carstat golden add`")

    async def go() -> list[dict[str, Any]]:
        async with build_app(use_db=not no_db) as app:
            out = [await g.run_case(app.router, c) for c in cases]
        if alert and (bad := [r for r in out if not r["ok"]]):
            await _golden_alert(bad)
        return out

    results = asyncio.run(go())
    click.echo(json.dumps(results, indent=2, ensure_ascii=False))
    sys.exit(0 if all(r["ok"] for r in results) else 1)


async def _golden_alert(bad: list[dict[str, Any]]) -> None:
    from redis.asyncio import Redis

    from carstat.ops.alerts import Alerter

    s = get_settings()
    redis = Redis.from_url(s.redis_url)
    try:
        alerter = Alerter(s, redis)
        for r in bad:
            await alerter.send(
                "golden", r["name"], f"Carstat: golden query failed: {r['name']}", "\n".join(r["problems"])
            )
    except Exception as e:  # the report on stdout still says what failed
        click.echo(f"alert not sent: {e}", err=True)
    finally:
        await redis.aclose()


def _trim(x: Any, n: int = 5) -> Any:
    if isinstance(x, list):
        return [_trim(i, n) for i in x[:n]] + ([f"... {len(x) - n} more"] if len(x) > n else [])
    if isinstance(x, dict):
        if "rows" in x and isinstance(x["rows"], list):
            return {**x, "rows": _trim(x["rows"], n)}
        return {k: _trim(v, n) for k, v in x.items()}
    if isinstance(x, str) and len(x) > 300:
        return x[:300] + "…"
    return x


if __name__ == "__main__":
    main()
