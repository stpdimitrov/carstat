"""Live check of the automatic setup on sites the code has never seen. Needs the model settings (CARSTAT_LLM_*), or
CARSTAT_LLM_PROVIDER=claude-code for the machine owner's own Claude Code sign-in.

    uv run python scripts/recipe_learn_live.py                       # all of them, one at a time
    uv run python scripts/recipe_learn_live.py nettiauto.com         # one site
    uv run python scripts/recipe_learn_live.py --home /tmp/learned   # where recipes are kept

Per site: the model sets it up with 3 test searches, then 5 other searches run twice without the model, two of them
to the last page, and the first, middle and last entry of each are opened. Only then the recipe is kept in
<home>/recipes. The stealth route and its challenge solver are never used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

from carstat.app import build_app
from carstat.config import Settings
from carstat.core.router import Router
from carstat.ops.logs import setup_logging
from carstat.recipes.ai import make_ai
from carstat.recipes.onboard import onboard, standard

SITES = ["nettiauto.com", "polovniautomobili.com", "standvirtual.com"]


async def one(router: Router, settings: Settings, site: str) -> bool:
    print(f"{site}: started", flush=True)
    ai, t = make_ai(settings), time.monotonic()

    def tell(row: dict[str, object]) -> None:
        print(json.dumps(row, ensure_ascii=False), flush=True)

    try:
        got = await onboard(router, ai, site, standard(), settings.home, tell=tell)
    finally:
        await ai.aclose()
    made = got.learned
    row = {
        "site": site,
        "set_up": bool(made and made.recipe),
        "why_not": got.why[:1500],
        "minutes": round((time.monotonic() - t) / 60, 1),
        "model_calls": ai.usage.calls,
        "tokens": [ai.usage.input_tokens, ai.usage.output_tokens],
        "models": sorted(ai.usage.models),
        "refused": made.refused if made else [],
        "steps": made.steps if made else [],
        "recipe": made.recipe.model_dump(exclude_defaults=True, exclude={"names"}) if made and made.recipe else None,
    }
    print(json.dumps(row, ensure_ascii=False), flush=True)
    if got.path:
        print(f"{site}: saved {got.path}")
    print(f"{site}: {'PASS' if got.recipe else 'FAIL'}", flush=True)
    return got.recipe is not None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sites", nargs="*", default=SITES)
    ap.add_argument("--home", type=Path, help="keep recipes here (default: a new temporary folder)")
    a = ap.parse_args()
    setup_logging("INFO", json_logs=False)  # every step and model answer as it happens: a cut-off run still tells
    home = a.home or Path(tempfile.mkdtemp(prefix="carstat-learned-"))
    settings = Settings(home=home, apianything_enabled=False)
    gate = asyncio.Semaphore(1)  # free models allow few calls: finish one site before the next
    async with build_app(settings, use_db=False) as app:

        async def run(site: str) -> bool:
            async with gate:
                try:
                    return await one(app.router, settings, site)
                except Exception as e:
                    print(f"{site}: FAIL ({type(e).__name__}: {e})", flush=True)
                    return False

        passed = sum(await asyncio.gather(*(run(s) for s in a.sites)))
    print(f"set up alone and searched: {passed}/{len(a.sites)} sites; recipes in {home / 'recipes'}")
    return 0 if passed == len(a.sites) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
