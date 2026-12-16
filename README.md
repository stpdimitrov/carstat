# Carstat

Universal scraping service. One router in front of two libraries, used as dependencies:

- [api-anything](https://github.com/goodnight000/api-anything): learned JSON operations for sites (catalog + learn)
- [Scrapling](https://github.com/D4Vinci/Scrapling): HTTP fetch, browser rendering, anti-bot stealth, adaptive selectors

Domain-agnostic: no car-specific logic in the core.

## Status: Phase 1 (spike)

Router ladder, adapters, block detector, CLI. Postgres, normalizer, API and workers come in phases 2–4.

```
request (url | query | site+query)
  └─ Router (per-site memory)
       1 catalog  api-anything find → call op            (JSON)
       2 learn    api-anything learn_site, then call     (needs trigger template + 3 example arg sets)
       3 http     Scrapling Fetcher (curl_cffi, Chrome TLS)
       4 browser  Scrapling StealthyFetcher               (JS rendering)
       5 stealth  StealthyFetcher + solve_cloudflare      (ONLY after a detected block)
       → needs_human                                     (never loops)
```

## Setup

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), Node ≥ 22.13 (api-anything server).

```sh
uv sync
uv run scrapling install        # downloads the browsers for routes 4-5
npx -y api-anything --version   # optional pre-fetch; Carstat spawns `api-anything serve` itself
```

To reuse an already running api-anything server: `CARSTAT_APIANYTHING_URL=http://127.0.0.1:8787`.
All settings: `carstat/config.py` (env prefix `CARSTAT_`).

## Use

```sh
uv run carstat fetch https://books.toscrape.com/ -s price=.price_color::text
uv run carstat fetch "BMW 550 lots"
uv run carstat fetch camry --site iaai.com
uv run carstat fetch https://site.com/x --start stealth -v
uv run carstat profile books.toscrape.com
uv run python scripts/spike.py   # phase-1 spike on 3 sites + a free-text query
```

Exit code 0 = done, 2 = needs_human / no_data. Output is JSON: route that won, every attempt with
its outcome, and extracted data (page basics, JSON-LD, named selectors).

## Layout

```
carstat/
  adapters/apianything/   the only code importing api_anything
  adapters/scrapling/     the only code importing scrapling.fetchers
  core/block_detector.py  pure block / JS-shell / empty classifier
  core/router/            ladder + site profiles (JSON file now, Postgres in phase 2)
  extract/html.py         generic extraction (title, JSON-LD, adaptive selectors)
  cli.py, app.py, config.py
```

## Dev

```sh
uv run pytest -q && uv run ruff check . && uv run mypy carstat
```
Tests are offline: recorded HTML fixtures and a local HTTP server.
