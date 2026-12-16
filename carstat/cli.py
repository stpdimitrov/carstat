"""carstat CLI.

carstat fetch https://example.com/page --select price=.price
carstat fetch "BMW 550 lots"
carstat fetch "camry" --site iaai.com
carstat profile example.com
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

import click

from carstat.app import build_router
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
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format='{"ts":"%(asctime)s","lvl":"%(levelname)s","log":"%(name)s","msg":"%(message)s"}',
        stream=sys.stderr,
    )
    if not verbose:
        from scrapling.core.utils import log as scrapling_log  # type: ignore[attr-defined]  # resets to INFO on import

        scrapling_log.setLevel(logging.ERROR)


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
@click.option("--save-raw", type=click.Path(path_type=Path), help="Write the raw body to this file.")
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
    save_raw: Path | None,
    full: bool,
) -> None:
    """Fetch TARGET (a URL or a free-text query) through the router and print JSON."""
    is_url = target.startswith(("http://", "https://"))
    req = FetchRequest(
        url=target if is_url else None,
        query=None if is_url else target,
        site=site,
        op=op,
        op_args=_kv(args, "--arg") or None,
        learn=LearnSpec.model_validate_json(learn_json) if learn_json else None,
        selectors=_kv(selects, "--select"),
        wait_selector=wait_selector,
        start_route=Route[start.upper()] if start else None,
        max_route=Route[max_route.upper()],
    )

    async def go() -> Any:
        with build_router() as router:
            return await router.fetch(req)

    res = asyncio.run(go())
    if save_raw and res.raw:
        save_raw.write_bytes(res.raw)
    out = res.model_dump(mode="json")
    out["route"] = res.route.label if res.route else None
    for a in out["attempts"]:
        a["route"] = Route(a["route"]).label
    if not full:
        out["data"] = _trim(out["data"])
    click.echo(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    sys.exit(0 if res.status == "done" else 2)


@main.command()
@click.argument("domain")
def profile(domain: str) -> None:
    """Show the stored site profile for DOMAIN."""
    p = JsonProfileStore(get_settings().profiles_file).get(domain)
    click.echo(p.model_dump_json(indent=2) if p else "null")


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
