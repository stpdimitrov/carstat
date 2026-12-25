# Carstat

Universal scraping service. One router in front of two libraries, used as dependencies:

- [api-anything](https://github.com/goodnight000/api-anything): learned JSON operations for sites (catalog + learn)
- [Scrapling](https://github.com/D4Vinci/Scrapling): HTTP fetch, browser rendering, anti-bot stealth, adaptive selectors

**Domain-agnostic.** The core (router, block detector, extraction, storage, normalizer pipeline, CLI) knows no
data domain; `tests/test_universal.py` enforces it. Cars are one example plugin, like products or listings.

## Status: Phase 4 (ops, local)

Phase 1: router ladder, adapters, block detector, CLI. Phase 2: Postgres + Alembic, site profiles in the
DB, universal normalizer with a schema registry, job pipeline. Phase 3: HTTP API, Redis queues with two
worker pools, per-domain rate limits, webhooks, API keys, multi-site discovery. Phase 4: schedules,
alerts, Prometheus metrics, JSON logs, Docker image + full compose stack, web UI, faster stealth.
Render deployment (phase 5) comes next.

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
docker compose up -d postgres redis   # local Postgres 16 + Redis 7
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

Exit code 0 = done, 2 = needs_human / needs_review / no_data. Output is JSON: route that won, every attempt with
its outcome, and extracted data (page basics, JSON-LD, named selectors).

## Run everything in Docker

```sh
cp .env.example .env                # optional: alerts, proxy, ...
docker compose up -d --build        # postgres, redis, migrate, api, worker-light, worker-browser
docker compose exec api carstat apikey create ui
open http://localhost:8000/ui       # paste the key; Jobs, Records, Sites, Schedules
```

One image serves every role (`carstat api`, `carstat worker light|browser`); it bundles Scrapling's
Chromium and Node 22 + api-anything. Ports bind to 127.0.0.1 only. Data (browser profiles, adaptive
selector DB) lives in the `carstatdata` volume.

## Service (local)

```sh
uv run carstat apikey create my-app          # prints the key once (stored hashed)
uv run carstat api                           # http://127.0.0.1:8000/docs
uv run carstat worker light                  # catalog, learn, http: many jobs at once
uv run carstat worker browser                # browser + stealth: few jobs at once
```

```sh
curl -s -X POST localhost:8000/v1/jobs -H "X-API-Key: $KEY" -H 'content-type: application/json' \
  -d '{"url": "https://books.toscrape.com/", "webhook_url": "https://my.app/hooks/carstat"}'
curl -s localhost:8000/v1/jobs/<id> -H "X-API-Key: $KEY"           # status, attempts, child jobs, records
curl -s 'localhost:8000/v1/records?schema=product&where={"currency":"EUR"}' -H "X-API-Key: $KEY"
curl -s 'localhost:8000/v1/records/export?format=csv' -H "X-API-Key: $KEY" > records.csv
curl -s -X PATCH localhost:8000/v1/sites/site.com -H "X-API-Key: $KEY" -d '{"rate_per_min": 5}' \
  -H 'content-type: application/json'                                # override what the router learned
```

| Endpoint | |
|---|---|
| `POST /v1/jobs` | queue a scrape (`url` \| `query` \| `site`+`query`), returns 202 at once |
| `GET /v1/jobs[/{id}]` | status, route, attempts, children, records written by the job |
| `GET /v1/records` | filters `schema`, `source`, `valid`, `since`, `where` (JSON containment), cursor paging |
| `GET /v1/records/{id}` | record with its change history |
| `GET /v1/records/export` | stream CSV or JSON |
| `GET/PATCH /v1/sites[/{domain}]` | learned site profiles; force a route, selectors, rate, concurrency, or reset |
| `GET /health` | Postgres + Redis (no key) |
| `GET/POST /v1/schedules`, `GET/PATCH/DELETE /v1/schedules/{id}`, `POST /v1/schedules/{id}/run` | recurring jobs (cron, UTC) |
| `GET /metrics` | Prometheus (no key) |
| `GET /ui` | web UI (no key for the page; it calls the API with the key you paste) |

How a job runs: every job starts on the **light** queue (rungs 1-3). If it needs a browser the router
returns `escalate` and the job moves to the **browser** queue, continuing from that rung (a block goes
straight to stealth). Each pool takes a per-domain slot from Redis first (token bucket + concurrency
lease, shared by all worker processes); a busy domain defers the job instead of blocking a worker.
Crashes retry with backoff (`CARSTAT_MAX_TRIES`). A free-text query without a site fans out to one child
job per candidate site from the api-anything catalog; the parent closes when all children finish. A
`webhook_url` gets one POST when the job (or parent) finishes. `CARSTAT_AUTH_REQUIRED=false` turns keys
off for local use.

## Lists without selectors

With no `selectors`, every fetched page is also scanned for a listing: a run of sibling elements with the
same shape (cards, rows, results) that each carry a link and text, or a table with a header row. Each
item becomes its own record: `title`, `url`, `image`, `price`, `description`, every `Label: value` /
`<dt>`/`<dd>` pair as its own field, and `text`. Navigation, headers and footers are ignored. A publisher's
own JSON-LD list still wins when there is one; a page with no list stays one page record.

## Search a site (site + query)

Send `{"site": "shop.example", "query": "blue lamp"}` (in the UI or CLI, `shop.example blue lamp` or
`https://shop.example/ blue lamp` works too). Carstat asks api-anything first; if it has nothing, it reads
the site's home page (through the same http -> browser -> stealth ladder), finds its search box
(schema.org SearchAction or a GET search form), saves that template on the site profile, and fetches the
results page. If a site searches only through JavaScript, set the template yourself:
`PATCH /v1/sites/shop.example {"search_url": "https://shop.example/search?q={query}"}`.
Forms guarded by a captcha/token field are skipped (Carstat never solves those). If the search page bounces
back to the home page, the template is marked unusable (`search_url_unusable`, cleared when you PATCH a new
`search_url`) and Carstat browses instead: it follows up to two same-site links whose path or text names the
query (e.g. `/acme/` then `/acme/blue-lamp/`) and keeps only listed items that mention the rest of the query.
If nothing matches, the job ends `needs_human` with no records: the front page is never stored as a search
result. A `url` with spaces is rejected with a hint. A page the site answers with 404/410 ends as `not_found`.

**The site's own search form.** Before browsing links, Carstat reads the forms on the home page and on the
site's search page (a link whose path or text says search, in common languages): lists (`<select>`) get the
options named by the words (`Acme`, `Alfa Blue`, counts like `(717)` ignored), the two year lists or year boxes
get the range (from/min/ot/von... vs to/max/do/bis..., else first/second), price boxes the price range, a text
box the words left. GET and POST forms both work, in the form's own charset (e.g. windows-1251). HTTP sends
the fields; browser rungs fill and submit the real form on the page, so lists the page fills after a change
(the second list depending on the first) get the leftover words too. Forms guarded by a captcha token are
never submitted. What worked is saved on the site profile: `search_form_page` (form page refilled per query)
or a `search_url` path template with `{query_path}` (`word/word`) / `{query_slug}` (`word-word`) learned from
the site's own listing URLs. Sign-in and captcha pages are never taken as a listing: such sites end
`needs_human`.

**Typing into the search box (browser).** When the page has no form Carstat can read (a search box the page's
script builds, an Angular/React box with no name), a browser opens the home page, types the words into its
search box as a person would and presses Enter. The address the results open at, with the words replaced by
`{query}` (per-visit parameters such as `qId`, `sfId`, `utm_*` dropped), becomes the site's `search_url`, so
the next query, any make or model, goes straight to it.

**The page's own data calls.** Browser pages keep the JSON their own XHR/fetch calls answer. When a call holds
far more entries than the page renders (results drawn by script, "load more" lists), those entries are the
listing, and the call (address, method, body, `{query}` where the words were) is saved on the site profile as
`data_call`. Entries kept in the page's JSON scripts (`__NEXT_DATA__`) are read the same way.
api-anything's `learn` needs a trigger template plus three real example argument sets, so a saved `data_call`
is what to hand it once a site has answered three different queries.

**Regression over real sites.** `uv run python scripts/site_regress.py [sites...] [--max http|browser|stealth]` (default stealth)
runs ~10 site + query cases live (no Postgres, fresh CARSTAT_HOME) and prints a verdict per site: ok, partial
(some items miss the words/range: a bug), no_data, blocked.

**Words and filters.** The query is split into words and ranges: `acme 540 from 2024 to 2024`,
`blue lamp 2019-2021 under 500`, `since 2018`, `2020+`, `between 10 and 20`, `от 2020 до 2022`. 4-digit 1900..2100
numbers are years, other ranges are prices; numbers that are part of a name (540) stay words. Only the words go to
the site (search box, link and path matching). Every page of the listing is then filtered: words softly (all kept
if no item names them), ranges strictly (an item's year comes from its title/fields, else the first year in its
text). Nothing in range ends `no_data`, never with unrelated items. Explicit `"filters": {"words": [...],
"year_min": 2024, "year_max": 2024, "price_min": .., "price_max": ..}` on a job win over the parsed text, and
also work on plain `url` jobs. Links to single entries (a page's own listed items, or paths with a long id) are
never browsed as a search result; when no link names the words, Carstat tries listing paths built like the
site's own (`/<section>/<sub>/<word>/<word>`, sections taken from the home page's links).

**Listing pages.** A result page that lists items is followed to its next pages (`<link rel="next">`, a
"Next"/&raquo; link, or the numbered link for page N+1 in a pager), up to `max_pages` (API/UI field, CLI `--pages`).
The default `0` means all: page 1 is read for the page count (highest number in the pager or a "Last" link,
"page 1 of N", or "N results" / items per page), capped by `CARSTAT_MAX_PAGES_CAP` (default 100); with no count
shown it follows next links up to the cap. `stats.total_pages` and `stats.pages_scraped` report both. An API
answer through api-anything that carries `total` / `total_pages` fields gets them in its stats too. Items from every page are merged into one result (deduplicated by URL), and narrowing by the
query's leftover words runs over all pages. It stops early on a failed page, a bounce to the front page, a
repeated page or a page with no new items; `stats.pagination` says how far it went.

## Set-up sites (recipes)

A site with a recipe (`carstat/recipes/sites/<domain>.json`, or one learned on this machine in
`<CARSTAT_HOME>/recipes`) is searched the same way every time: the site's own search address, names, ranges and
paging, with no guessing and no model. Each entry is checked against the query and the number of entries against the
site's own count. A name the site doesn't have ends `needs_human`; a page that no longer fits ends `needs_review`.
`CARSTAT_RECIPES=false` turns this off.

**New sites are set up by themselves.** The first search that names a site without a recipe sets that site up, then
answers from it. The model gets 3 standard searches to work with; the recipe is kept only when 5 others it never saw
pass twice, with their links opened. This takes some minutes (at most `CARSTAT_ONBOARDING_TIMEOUT_S`, 1800); a queued
job waits in the browser pool. It happens only when a model is configured, for the kinds of things listed in
`carstat/recipes/searches.json`, and never for a site whose route you already approved. When the site
blocks the setup (a bot check, say), the search stops there with `needs_human` and says so; it doesn't go on to the
stealth route. After any other failure the search goes on the general way (below). The next try is after `CARSTAT_ONBOARDING_RETRY_DAYS` (1); the reason and every step are in
`<CARSTAT_HOME>/onboarding/`. `carstat recipe learn SITE` tries again at once. `CARSTAT_ONBOARDING=false` turns it off.

The model: `CARSTAT_LLM_API_KEY`, or `CARSTAT_LLM_PROVIDER=claude-code` for
the Claude Code sign-in of this machine's owner (their own use only; it counts toward their plan). The setup never
uses the stealth route or its challenge solver, and stops at a site that blocks it.

## Wrong-data guards

Nothing from a listing is stored until it passes these checks (`carstat/quality/`). A run that fails ends
**`needs_review`**: the payload is kept for you, no record is written, the route it learned is not saved, and an
alert goes out (`CARSTAT_ALERT_*`).

1. **Every item matches the query.** Words, year and price range are checked per item; misfits are dropped. When
   fewer than `CARSTAT_MIN_MATCH_RATE` (0.6) of the items match, the page is the wrong page and the run is held.
   Words already in a browsed category path (`/acme/540/`) count as matched.
2. **Count cross-check.** The result count the page shows ("1 234 results", "Намерени 57 обяви") must agree with
   the items scraped, within `CARSTAT_COUNT_TOLERANCE` (0.15), when every page was read. "0 results" plus items
   (suggestions) is held too.
3. **You approve each new route once.** The first site+query result over a route Carstat hasn't used for that
   site before (`search_url:<template>`, `form:<page>`, `browse`, `api:<site>:<op>`) is held. Approving stores it
   and locks the route; a later run that finds its listing another way is held again. A `search_url` you set via
   PATCH counts as approved. Set-up sites skip this: test searches proved their route. `CARSTAT_REQUIRE_SITE_CONFIRMATION=false` turns this off.
4. **AI second opinion (optional).** `uv sync --extra judge`, `ollama pull llama3.1`, `CARSTAT_LLM_JUDGE=true`:
   [ScrapeGraphAI](https://github.com/ScrapeGraphAI/Scrapegraph-ai) reads a new route's page (no second request)
   and says whether it's the result list for the query; its verdict is shown with the held job and a "no" is
   added as a reason. It never approves anything. Other models: `CARSTAT_LLM_JUDGE_MODEL=openai/gpt-4o-mini` +
   `CARSTAT_LLM_JUDGE_API_KEY`. Bulk scraping stays on Scrapling.
5. **Golden queries, nightly.** `carstat golden add <site> "<query>"` runs once and, if it passes, saves the
   case with its route and expected count (`<CARSTAT_HOME>/golden.json`). `carstat golden run --alert` re-runs
   all of them, exits 1 and alerts when one is held, returns too few items, or the route changed. Cron:
   `0 3 * * * cd ~/carstat && uv run carstat golden run --alert`.

| Review | |
|---|---|
| `GET /v1/jobs?status=needs_review` / `carstat review list` | held jobs with reasons and a sample of items |
| `POST /v1/jobs/{id}/approve {"skip_checks": ["count"]}` / `carstat review approve <id>` | store the records, lock the route (optionally turn a check off for the site) |
| `POST /v1/jobs/{id}/reject` / `carstat review reject <id>` | store nothing, forget the route |
| UI: Jobs, click a held job | Approve / Reject buttons |

## Ops

**Schedules.** `POST /v1/schedules {"name": "lamps", "cron": "0 */6 * * *", "job": {...same body as /v1/jobs}}`.
The light worker checks due schedules every minute (one tick across all workers; rows claimed with
`FOR UPDATE SKIP LOCKED`). Missed runs are not replayed, and a run is skipped while the previous one is
still queued or running. Each run is a normal job (`schedule_id` set; webhook included).

**Alerts.** Set `CARSTAT_ALERT_WEBHOOK_URL` (Slack-compatible JSON) and/or SMTP settings. Sent when a job
ends `needs_human` and when a site fails `CARSTAT_ALERT_FAILURE_STREAK` jobs in a row; at most one per
site and kind per `CARSTAT_ALERT_COOLDOWN_S`.

**Metrics** (`/metrics`, computed from Postgres + Redis, so every process counts): `carstat_jobs_total`
by status and pool, `carstat_route_attempts_24h` and mean ms by rung and outcome,
`carstat_site_success_ratio_24h`, `carstat_job_seconds_24h` p50/p95 by winning route, `carstat_records`,
`carstat_schedules`, `carstat_queue_depth`.

**Logs.** One JSON object per line on stderr; inside a worker every line carries `job_id` and `pool`
(`docker compose logs worker-browser | grep <job id>`). `CARSTAT_LOG_JSON=false` for plain text.

**Stealth latency.** Browser routes keep one warm browser per site per worker (LRU, at most
`CARSTAT_BROWSER_MAX_SESSIONS`, closed after `CARSTAT_BROWSER_SESSION_IDLE_S`), with a persistent profile
per site under `<home>/browser-profiles/`. The Cloudflare clearance cookie survives between pages and
worker restarts, so usually only the first page of a site pays for a challenge solve. Pages with no
challenge markers skip Scrapling's ~5 s Turnstile poll. Locally: a stealth page with no challenge went
from 6.2 s (one-shot browser) to 0.5 s (warm). `CARSTAT_BROWSER_SESSIONS=false` restores one-shot browsers.

## Data model (Postgres)

| table | what |
|---|---|
| `jobs` | every request: status (done / no_data / needs_human / needs_review / rejected / error), route, attempts, stats |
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
    jsonld_types = ("JobPosting",)  # auto-detect from JSON-LD
    detect_keys = ("salary", "employer")  # auto-detect from field names
    employer: str | None = None
    salary: str | None = None


@site_mapping("jobs.example", "job_posting")  # optional, per-source field mapping
def _m(row):
    return {"title": row["role"], "employer": row["org"], "url": row["link"]}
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
  quality/                validation gate (match, count), optional AI judge, golden queries
  service.py              one job end-to-end: route -> raw -> normalize -> records
  api/                    FastAPI app, API keys, request/response schemas
  workers/                arq tasks (light/browser pools), Redis domain limiter, webhooks
  discovery/fanout.py     free-text query -> one child job per candidate site
  ops/                    scheduler, alerts, Prometheus metrics, JSON logs
  api/static/ui.html      web UI (no build step)
  cli.py, app.py, config.py
```

## Dev

```sh
uv run pytest -q && uv run ruff check . && uv run mypy carstat
```
Tests are offline: recorded HTML fixtures and a local HTTP server. DB tests run when
`CARSTAT_TEST_DATABASE_URL` is set, Redis tests when `CARSTAT_TEST_REDIS_URL` is set (CI provides both);
both test databases are wiped.
