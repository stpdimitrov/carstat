# Extraction v2: generate, validate, then ask the model

Status: prototype behind `CARSTAT_EXTRACT_ENGINE=v2` (default stays `v1`).

## Why

The v1 engine guesses a listing from the page layout: the biggest repeated group of cards, a title from the
first heading or longest link, a URL from the most repeated link. On 10 sites it had never seen (holdout,
2026-12-19), 4 of 10 came back clean. The failures are guesses that went wrong, not missing rules:

| site | v1 failure | class |
|---|---|---|
| subito.it | 30 entries, every URL null | entries opened by script; addresses only in `__NEXT_DATA__` |
| carsales.com.au | 26/29 titles are prices, links to a price-info modal on a CDN and a help page | wrong field picked |
| bilbasen.dk | titles "Forhandlerlogo" | image alt of a dealer logo as name |
| marktplaats.nl | one entry without a link, "Bewaren in Mijn Favorieten" prefix, lease ads, parts | wrong field / not an entry |
| coches.net | never found the listing page | navigation |
| lacentrale.fr, cargurus.com | DataDome, 406 filter | bot wall: not a code problem |

Adding one more rule per failure has stopped converging: each rule fixes one site and risks another.

## Design

One principle: **every source proposes candidate lists; one validator decides.** No source is trusted
because of where it came from.

```
page ─┬─ 1. recipes this site taught us (CSS, stored on the site profile)      free, deterministic
      ├─ 2. structured data: JSON-LD, JSON scripts (__NEXT_DATA__ …),          free, deterministic
      │     inline state (window.__INITIAL_STATE__ = …), Next.js flight data,
      │     the page's own data calls (XHR/fetch, browser routes)
      ├─ 3. v1 layout groups (as candidates only)                              free
      │
      ├─ validate each: clean entry = a name (not a price/date/shared label)
      │   + its own link to a page on this site (not a modal, asset, API, help or account page)
      │   accepted when ≥ 3 clean and ≥ 70 % clean; unclean entries are dropped and counted
      │
      └─ 4. nothing clean (or only a layout guess that dropped entries) → Claude reads the compacted page
            → typed entries + a CSS recipe. Entries are validated the same way. When the recipe
            reproduces ≥ 60 % of Claude's links, it is stored on the site profile: later pages of that
            layout run the recipe without the model. A recipe that stops validating is skipped and the
            model is asked again (re-learn on failure).
```

Navigation: when the search template, the site's links, its forms, guessed paths and typing into the search
box all fail, Claude gets the home page's links and forms (one call) and names the listing address or a
`{query}` template. What works is saved as the site's `search_url`, so the call is paid once per site.

The engine stays domain-agnostic (the repo rule, `tests/test_universal.py`): entries are title, url, price,
date, location and the page's own named fields; mapping `vehicleModelDate` or "Kilometerstand" to a year or
a mileage stays in the normalizer's schema plugins. The model is told nothing about cars.

## Pushback on the proposed design

- **No fixed vehicle schema in the extractor.** The project goal is "scrape any data", and the core holds no
  domain terms. The model returns generic entries plus labelled fields; the vehicle plugin maps them.
- **The model writes selectors; it doesn't read every page.** Per-page LLM extraction costs on every run
  and is not reproducible. Here the model is a one-off teacher; recipes and structured data do the daily work.
- **The model's answer is not trusted either.** Its entries and its recipe go through the same validator as
  any rule. A wrong answer is dropped, not stored.
- **No result beats a wrong result.** When nothing validates and the model is off, v2 returns no entries
  (the run is held), where v1 returned prices as titles.
- **Walls stay out of scope.** DataDome and request filters need `CARSTAT_PROXY` or a person; better
  extraction can't help there. The best reachable holdout score is 8/10.

## Cost

Model: `claude-haiku-5-5` ($0.10 in / $0.50 out per million tokens), effort `low`, structured outputs.
The compacted page is capped at 60 000 characters (about 15 000 tokens).

| call | input | output | cost |
|---|---|---|---|
| read a listing page (worst case) | ~15k | ~3k (60 entries + recipe) | ~$0.003 |
| navigation (links + forms) | ~3–8k | ~0.2k | ~$0.001 |

A site seen for the first time costs at most a few calls (about $0.01). After that a site with structured
data or a learned recipe costs $0. Hard cap: `CARSTAT_LLM_CALLS_PER_SITE` (default 6) per process. These
are estimates from the caps; the live run prints the measured tokens per site.

## Turning it on

```
uv sync --extra llm
ant auth login            # or set ANTHROPIC_API_KEY
uv run python scripts/site_regress.py --set holdout --engine v2 --save /tmp/pages
uv run python scripts/extract_compare.py /tmp/pages     # v1 vs v2 on the saved pages, offline
```

Without credentials v2 still runs steps 1–3. A failed sign-in (`AuthenticationError`) turns the model off
for the run and says so: `!! MODEL OFF ... run ant auth login` at the top and bottom of the regress report,
and `llm: off (...)` per page.

**AI mode** (`CARSTAT_AI_MODE`, `--ai` on site_regress): `onboard` (default) calls Claude only for a site
with no successful run yet. Onboarding stores the recipe and listing address on the site profile; every
later run uses them with no model call. `always` calls it whenever the rules fail; `off` never.

Settings: `CARSTAT_EXTRACT_ENGINE` (v1|v2), `CARSTAT_EXTRACT_LLM`, `CARSTAT_LLM_MODEL`, `CARSTAT_LLM_EFFORT`,
`CARSTAT_LLM_MAX_PAGE_CHARS`, `CARSTAT_LLM_CALLS_PER_SITE`, `CARSTAT_AI_MODE`.

**Free models via a gateway** (`CARSTAT_LLM_BASE_URL`, `CARSTAT_LLM_API_KEY`): any server that speaks
Anthropic's Messages API, such as FreeLLMAPI (`http://localhost:3001`). Claude model names there are
aliases, so another model answers: carstat then asks for JSON in the prompt instead of structured outputs,
validates it with the same schema (one retry), reports the model that answered, and counts $0. Its
recipes go through the same gate as Claude's before they are saved. OpenRouter works the same way
(`https://openrouter.ai/api`, model `openrouter/free` or any `...:free` id); `CARSTAT_LLM_FREE_ONLY=true`
refuses any other model id. Models are tried as a chain: `CARSTAT_LLM_MODEL`, then
`CARSTAT_LLM_FALLBACK_MODELS` (comma-separated); with free-only on OpenRouter and no list, a built-in free
chain ending in `openrouter/free`. A 429 gets one wait-and-retry, then the next model (that model rests 5
minutes); a model that is missing, rejects the request or gives no valid JSON passes to the next. The model
is off for the run only when every model is rate-limited.

## Second holdout run fixes (no model)

- **Record links, not category/filter links.** A link is an entry when its address carries an id (≥5
  digits, hex/uuid, or a random mixed-case token). When the page links ≥6 such records, candidates whose
  links mostly lack ids are rejected and scores are weighted by id share; site search's listing pick uses
  the same weight (marktplaats now picks the result list, not the facet links).
- **`links` source** (`anchored.py`): entries built from the record links themselves; the card is the
  largest element owning one record, the title is the card text that spells the link's slug (carsales:
  real titles, not prices or "Details").
- **Site's own spelling.** A query word under a quarter of entries mention, while most name the rest, is
  let off (bilbasen "VW Golf" for "Volkswagen Golf"); at most half the words.

Offline on the run's saved pages, no model: v1 5/10, v2 7/10 (carsales 30/30, marktplaats 26/26, bilbasen
30/30, subito 36/36). Not reachable without the model or a proxy: coches.net (navigation), lacentrale and
cargurus (bot walls, need `CARSTAT_PROXY`).

## Code

`carstat/extract/v2/`: `structured.py` (sources), `validate.py` (the gate), `recipe.py` (CSS recipes),
`compact.py` (the page the model reads), `llm.py` (Claude client, usage ledger), `navigate.py`,
`engine.py` (order and choice). Hooks: `adapters/scrapling/fetchers.py` (`_extract_v2`),
`discovery/site_search.py` (`by_content` uses v2's lists; step 6 asks the model for an address),
`SiteProfile.extract_recipes`.

## Not done yet

- Holdout scores: the sites can't be reached from the build machine; the live run on a Mac gives them.
- Relevance (lease ads, parts among results) is handled only where the model reads the page (`kind`).
- Recipes live on the site profile; a per-layout key (search page vs category page) would help sites
  with several listing layouts. Up to 4 are kept and all are tried.
