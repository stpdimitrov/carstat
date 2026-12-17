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
@click.option("--pages", "max_pages", type=int, default=10, show_default=True, help="Listing pages to follow.")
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
