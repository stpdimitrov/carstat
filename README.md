# Carstat

Universal scraping service. One router in front of two libraries, used as dependencies:

- [api-anything](https://github.com/goodnight000/api-anything): learned JSON operations for sites (catalog + learn)
- [Scrapling](https://github.com/D4Vinci/Scrapling): HTTP fetch, browser rendering, anti-bot stealth, adaptive selectors

**Domain-agnostic.** The core (router, block detector, extraction, storage, normalizer pipeline, CLI) knows no
data domain; `tests/test_universal.py` enforces it. Cars are one example plugin, like products or listings.

## Status: Phase 2 (core)

Phase 1: router ladder, adapters, block detector, CLI. Phase 2: Postgres + Alembic, site profiles in the
DB, universal normalizer with a schema registry, job pipeline. API and workers come in phase 3, ops in phase 4.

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
docker compose up -d postgres   # local Postgres 16
cp .env.example .env
uv run carstat db upgrade       # Alembic migrations
uv run scrapling install        # downloads the browsers for routes 4-5
npx -y api-anything --version   # optional pre-fetch; Carstat spawns `api-anything serve` itself
```

To reuse an already running api-anything server: `CARSTAT_APIANYTHING_URL=http://127.0.0.1:8787`.
All settings: `carstat/config.py` (env prefix `CARSTAT_`).

## Use

```sh
uv run carstat fetch https://books.toscrape.com/ -s price=.price_color::text
uv run carstat fetch "hacker news sqlite"      # free text -> api-anything catalog
uv run carstat fetch sqlite --site hn.algolia.com
uv run carstat fetch https://site.com/x --start stealth -v
uv run carstat fetch https://shop.example/item --schema product   # store into Postgres (default)
uv run carstat fetch https://site.com/x --no-db                   # no DB: JSON route memory, nothing stored
uv run carstat records --schema vehicle --limit 10
uv run carstat renormalize <raw_response_id>                      # re-run normalizer on a stored payload
uv run carstat profile books.toscrape.com
uv run python scripts/spike.py   # phase-1 spike on 3 sites + a free-text query
```

Exit code 0 = done, 2 = needs_human / no_data. Output is JSON: route that won, every attempt with
its outcome, and extracted data (page basics, JSON-LD, named selectors).

## Data model (Postgres)

| table | what |
|---|---|
| `jobs` | every request: status (done / no_data / needs_human / error), route, every attempt, stats |
| `sites` | route memory per domain (winning route, needs_stealth, failures, remembered api-anything op) |
| `raw_responses` | every payload, zlib-compressed; identical bodies stored once (`storage_key = dup:<id>`) |
| `records` | normalized rows: `schema`, `dedupe_key` (unique per schema), `data` JSONB (GIN), `valid` + `errors`, first/last seen |
| `record_history` | one row per changed field per observation (price drops, status changes) |
| `api_keys` | hashed keys + per-key rate limit (used from phase 3) |

## Normalizer

Per row: per-site mapping (`normalize/sites.py`) → alias mapping → schema `enrich` → optional LLM
extractor (hook, off) → pydantic validation. Invalid rows are stored with `errors`, never dropped, and never
overwrite a valid record. Schemas (`normalize/schemas/`): `vehicle` (VIN + source lot), `product` (SKU / URL),
`real_estate` (listing id / URL), `generic` (canonical URL hash). Auto-detected from JSON-LD `@type` or field
names; force with `--schema`. Unknown data falls back to `generic`.

### Adding a data type (no core changes, no migration)

```python
# myplugins/job_posting.py
from carstat.normalize.registry import BaseRecord, register
from carstat.normalize.sites import site_mapping

@register
class JobPosting(BaseRecord):
    name = "job_posting"
    jsonld_types = ("JobPosting",)          # auto-detect from JSON-LD
    detect_keys = ("salary", "employer")    # auto-detect from field names
    employer: str | None = None
    salary: str | None = None

@site_mapping("jobs.example", "job_posting")   # optional, per-source field mapping
def _m(row): return {"title": row["role"], "employer": row["org"], "url": row["link"]}
```

Load it with `CARSTAT_PLUGINS=myplugins.job_posting`. Records land in the same `records` table (JSONB),
with dedupe, history and invalid-row handling for free. Working example: `tests/plugins/job_posting.py`.

## Layout

```
carstat/
  adapters/apianything/   the only code importing api_anything
  adapters/scrapling/     the only code importing scrapling.fetchers
  core/block_detector.py  pure block / JS-shell / empty classifier
  core/router/            ladder + site profile protocol (memory/JSON stores)
  extract/html.py         generic extraction (title, JSON-LD, adaptive selectors)
  normalize/              schema registry, schemas, site mappings, pipeline
  storage/                SQLAlchemy models, Alembic migrations, repository, Pg profile store
  service.py              one job end-to-end: route -> raw -> normalize -> records
  cli.py, app.py, config.py
```

## Dev

```sh
uv run pytest -q && uv run ruff check . && uv run mypy carstat
```
Tests are offline: recorded HTML fixtures and a local HTTP server. DB tests run when
`CARSTAT_TEST_DATABASE_URL` is set (CI provides Postgres); the test DB is wiped.
