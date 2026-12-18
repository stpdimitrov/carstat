from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator, model_validator

from carstat.core.models import LearnSpec, Route
from carstat.discovery.query import Filters

ROUTE_NAMES = [r.label for r in Route]


class JobIn(BaseModel):
    """One of: url | query | site+query."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    url: AnyHttpUrl | None = None
    query: str | None = Field(default=None, max_length=500)
    site: str | None = Field(default=None, max_length=255, description="domain or api-anything site name")
    schema_name: str | None = Field(default=None, alias="schema", description="normalizer schema; default auto")
    selectors: dict[str, str] = Field(default_factory=dict, description="name -> CSS selector")
    wait_selector: str | None = None
    op: str | None = Field(default=None, description="explicit api-anything op (with site)")
    op_args: dict[str, Any] | None = None
    learn: LearnSpec | None = None
    max_route: str = Field(default="stealth", description=f"highest rung: {ROUTE_NAMES}")
    filters: Filters | None = Field(default=None, description="words / year_min / year_max / price_min / price_max")
    max_pages: int = Field(default=0, ge=0, le=1000, description="listing pages to follow; 0 = all (auto-detected)")
    webhook_url: AnyHttpUrl | None = None

    @field_validator("site", mode="before")
    @classmethod
    def _site_host(cls, v: Any) -> Any:
        """Accept a pasted URL as the site: keep its host."""
        if isinstance(v, str) and v.strip().startswith(("http://", "https://")):
            from urllib.parse import urlsplit

            return (urlsplit(v.strip()).hostname or v).removeprefix("www.")
        return v.strip().strip("/") if isinstance(v, str) else v

    @field_validator("url", mode="before")
    @classmethod
    def _no_spaces(cls, v: Any) -> Any:
        if isinstance(v, str) and any(c.isspace() for c in v.strip()):
            raise ValueError(
                "url contains spaces. To search a site send site + query instead, "
                'e.g. {"site": "example.com", "query": "blue lamp"}'
            )
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _check(self) -> JobIn:
        if not (self.url or self.query):
            raise ValueError("need url or query")
        if self.max_route not in ROUTE_NAMES:
            raise ValueError(f"max_route must be one of {ROUTE_NAMES}")
        return self


class JobRef(BaseModel):
    id: str
    status: str
    site: str | None = None
    domain: str | None = None
    route: str | None = None


class JobOut(BaseModel):
    id: str
    status: str
    route: str | None
    domain: str | None
    queue: str | None
    tries: int
    parent_id: str | None
    request: dict[str, Any]
    attempts: list[dict[str, Any]]
    stats: dict[str, Any]
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    children: list[JobRef] = []
    records: list[dict[str, Any]] = []


class RecordOut(BaseModel):
    id: int
    schema_name: str = Field(serialization_alias="schema")
    dedupe_key: str
    valid: bool
    errors: list[Any] | None
    source: str | None
    source_url: str | None
    first_seen: datetime
    last_seen: datetime
    data: dict[str, Any]
    change: str | None = None  # only in job results
    history: list[dict[str, Any]] | None = None


class Page(BaseModel):
    items: list[RecordOut]
    next_cursor: int | None


class SiteOut(BaseModel):
    domain: str
    profile: dict[str, Any]
    updated_at: datetime | None = None


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_checks: list[str] = Field(
        default_factory=list, description='checks to turn off for this site: "count", "match"'
    )


class SitePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    winning_route: str | None = Field(default=None, description=f"{ROUTE_NAMES} or null to re-probe")
    needs_stealth: bool | None = None
    selectors: dict[str, str] | None = None
    rate_per_min: int | None = Field(default=None, ge=1, le=6000)
    max_concurrency: int | None = Field(default=None, ge=1, le=100)
    search_url: str | None = Field(
        default=None, description='site search page with "{query}", e.g. https://site.com/search?q={query}'
    )
    skip_checks: list[str] | None = Field(default=None, description='checks turned off for this site: "count", "match"')
    confirmed_routes: list[str] | None = Field(default=None, description="approved routes; [] = approve again")
    reset: bool = Field(default=False, description="forget everything learned about the site")

    @field_validator("skip_checks")
    @classmethod
    def _checks(cls, v: list[str] | None) -> list[str] | None:
        bad = set(v or []) - {"count", "match"}
        if bad:
            raise ValueError(f"unknown checks {sorted(bad)}: use count, match")
        return v

    @field_validator("search_url")
    @classmethod
    def _template(cls, v: str | None) -> str | None:
        marks = ("{query}", "{query_path}", "{query_slug}")
        if v is not None and (not v.startswith(("http://", "https://")) or not any(m in v for m in marks)):
            raise ValueError('search_url must be an http(s) URL containing "{query}", "{query_path}" or "{query_slug}"')
        return v


class ScheduleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    cron: str = Field(description='cron expression in UTC, e.g. "0 */6 * * *" or "@daily"')
    job: JobIn
    enabled: bool = True


class SchedulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cron: str | None = None
    job: JobIn | None = None
    enabled: bool | None = None


class ScheduleOut(BaseModel):
    id: int
    name: str
    cron: str
    enabled: bool
    request: dict[str, Any]
    webhook_url: str | None
    next_run_at: datetime
    last_run_at: datetime | None
    last_job_id: str | None
    runs: int
    created_at: datetime
    recent_jobs: list[JobRef] = Field(default_factory=list)
