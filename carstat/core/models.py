"""Request / result types shared by router, adapters and CLI."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from carstat.discovery.query import Filters


def utcnow() -> datetime:
    return datetime.now(UTC)


class Route(IntEnum):
    """Escalation ladder. Order = cost; lower is cheaper."""

    CATALOG = 1  # api-anything: known op in catalog
    LEARN = 2  # api-anything: learn op once, then call
    HTTP = 3  # Scrapling Fetcher
    BROWSER = 4  # Scrapling StealthyFetcher, plain (JS rendering)
    STEALTH = 5  # Scrapling StealthyFetcher + solve_cloudflare (only after a block)

    @property
    def label(self) -> str:
        return self.name.lower()


class LearnSpec(BaseModel):
    """What api-anything's learn_site needs: a URL template and three real example arg sets."""

    trigger: str  # e.g. https://site.com/search?q={q}
    args: dict[str, str]
    args2: dict[str, str]
    args3: dict[str, str]
    op: str | None = None
    description: str | None = None


class FormPost(BaseModel):
    """Submit a site's own form: HTTP posts the fields; browser routes open `page` and submit the real form."""

    page: str  # the page that holds the form
    index: int = 0  # which <form> on that page (document order)
    method: str = "get"
    fields: list[tuple[str, str]] = Field(default_factory=list)
    encoding: str = "utf-8"
    words: list[str] = Field(default_factory=list)  # still unplaced: browsers try dependent selects after a change


class FetchRequest(BaseModel):
    """One of: url | query | site+query. Domain-agnostic."""

    model_config = ConfigDict(populate_by_name=True)

    url: str | None = None
    query: str | None = None
    site: str | None = None  # domain or api-anything site name
    # Optional explicit api-anything call (skips catalog matching)
    op: str | None = None
    op_args: dict[str, Any] | None = None
    learn: LearnSpec | None = None
    schema_name: str | None = Field(
        default=None, alias="schema"
    )  # any registered schema; None = auto-detect, fallback generic
    selectors: dict[str, str] = Field(default_factory=dict)  # name -> css, for HTML routes
    wait_selector: str | None = None
    start_route: Route | None = None  # force a start rung (debug)
    # Listing pages: follow the site's next-page links up to this many pages, items merged into one result.
    # 0 = all: the total read from page 1 (pager, "page X of Y", result count), capped by CARSTAT_MAX_PAGES_CAP.
    max_pages: int = Field(default=0, ge=0, le=1000)
    # Narrow listed items: words that must appear, year / price ranges. With site+query, parsed from the query
    # ('from 2020 to 2024', 'under 500') and these explicit fields win.
    filters: Filters | None = None
    form: FormPost | None = None  # url is then the form's action
    # Browser routes: type this into the page's search box and press Enter (learn how a site searches)
    type_query: str | None = None
    # Browser routes: keep the JSON answers of the page's own data calls (XHR/fetch) in meta["json_calls"]
    capture_json: bool = False
    max_route: Route = Route.STEALTH  # caller's ceiling: rungs above it never run for this request
    # Set by the worker pool, never stored: rungs above it escalate to a heavier pool (ESCALATE + next_route).
    pool_max: Route | None = Field(default=None, exclude=True)
    # Internal, never stored: False = a failed run leaves the site profile untouched (a preliminary pass).
    record_failure: bool = Field(default=True, exclude=True)

    @model_validator(mode="after")
    def _one_target(self) -> FetchRequest:
        if not (self.url or self.query):
            raise ValueError("need url or query")
        return self

    @property
    def domain(self) -> str | None:
        if self.url:
            host = urlsplit(self.url).hostname or ""
            return host.removeprefix("www.") or None
        if self.site and "." in self.site:
            return self.site.removeprefix("www.")
        return None


class Outcome(StrEnum):
    OK = "ok"
    BLOCKED = "blocked"  # bot wall / challenge / 403 / 429
    NEEDS_JS = "needs_js"  # HTML is a JS shell: escalate to browser
    EMPTY = "empty"  # fetched fine but no useful data
    FAILED = "failed"  # error (network, adapter, op failure)
    SKIPPED = "skipped"  # rung not applicable to this request


class Attempt(BaseModel):
    route: Route
    outcome: Outcome
    detail: str = ""
    ms: int = 0
    status_code: int | None = None


class AdapterResult(BaseModel):
    outcome: Outcome
    detail: str = ""
    status_code: int | None = None
    final_url: str | None = None
    content_type: str | None = None
    raw: bytes | None = None  # raw body, always kept for re-normalization
    data: Any = None  # structured payload (JSON from api-anything, extracted fields from HTML)
    meta: dict[str, Any] = Field(default_factory=dict)  # e.g. api-anything site/op used


class JobStatus(StrEnum):
    DONE = "done"
    NO_DATA = "no_data"  # every applicable route ran fine but returned nothing
    NEEDS_HUMAN = "needs_human"  # blocked or failed everywhere: hand off to a person
    NOT_FOUND = "not_found"  # the site answered 404/410 for this URL: the page doesn't exist
    NEEDS_REVIEW = "needs_review"  # a check failed or the site's route is new: held, nothing stored
    ESCALATE = "escalate"  # stopped at max_route; continue from next_route on a heavier pool


class FetchResult(BaseModel):
    status: JobStatus
    route: Route | None = None
    domain: str | None = None
    attempts: list[Attempt]
    data: Any = None
    meta: dict[str, Any] = Field(default_factory=dict)
    raw_size: int | None = None
    raw: bytes | None = Field(default=None, exclude=True)
    next_route: Route | None = None  # set with ESCALATE
