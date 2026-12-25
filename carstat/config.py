"""Settings from env vars (prefix CARSTAT_)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CARSTAT_", env_file=".env", extra="ignore")

    home: Path = Path.home() / ".carstat"
    # api-anything: reuse a running `api-anything serve` if URL set, else spawn one per process.
    apianything_url: str | None = None
    apianything_token: str | None = None
    apianything_timeout_s: float = 90
    apianything_enabled: bool = True
    # Scrapling
    http_timeout_s: float = 30
    browser_timeout_ms: int = 60_000
    # longest wait for a page's network to go quiet (sites with ads/analytics/polling never do: the wait used
    # to run to the page timeout twice per page, ~60 s)
    network_idle_ms: int = 5_000
    proxy: str | None = None
    headless: bool = True
    # Storage
    database_url: str = "postgresql+psycopg://carstat:carstat@localhost:5432/carstat"
    store_raw_bodies: bool = True
    # replay the site's recipe (carstat/recipes/sites) for site + query, where there is one: no guessing, no model
    recipes: bool = True
    # a search on a site without a recipe sets that site up first, when there is a model for it (below)
    onboarding: bool = True
    onboarding_timeout_s: int = 1800
    onboarding_retry_days: float = 1  # after a failed setup
    # The model that sets up a new site (carstat/recipes/learn.py); replaying a recipe never calls one.
    # Any server speaking Anthropic's Messages API; unset: Anthropic. OpenRouter: https://openrouter.ai/api
    # "claude-code": the Claude Code command on this machine with the owner's own sign-in, for their own use;
    # no key is read or stored, and it counts toward their plan's limits
    llm_provider: Literal["api", "claude-code"] = "api"
    claude_code_model: str = "sonnet"
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str = "claude-haiku-5-5"
    llm_free_only: bool = False  # refuse any model that isn't an OpenRouter ":free" one
    # tried in order when a model is rate-limited or gone (comma-separated or a JSON list)
    llm_fallback_models: Annotated[list[str], NoDecode] = []
    # Normalizer
    llm_extraction: bool = False  # pluggable LLM extractor, off by default
    # Extra schema/site-mapping plugin modules, comma-separated (read by normalize.registry at load)
    plugins: str = ""
    # Queue / workers (Redis + arq)
    redis_url: str = "redis://localhost:6379/0"
    light_max_jobs: int = 20  # concurrent jobs per light worker process
    browser_max_jobs: int = 2  # browsers are memory heavy
    light_job_timeout_s: int = 180
    browser_job_timeout_s: int = 420
    max_tries: int = 3  # per pool; retries use exponential backoff + jitter
    # Per-domain politeness (token bucket + concurrency cap in Redis); site profile can override
    light_rate_per_min: int = 30
    light_concurrency: int = 4
    browser_rate_per_min: int = 10
    browser_concurrency: int = 1
    stealth_rate_per_min: int = 4
    limiter_max_wait_s: float = 60  # wait this long for a slot, then defer the job
    # Discovery
    discovery_max_sites: int = 5
    # API
    auth_required: bool = True
    default_key_rate_per_min: int = 60
    webhook_timeout_s: float = 10
    # Router
    reprobe_after_days: int = 7
    # Logs
    log_level: str = "WARNING"  # CLI default; api/worker commands use INFO
    log_json: bool = True
    # Scheduler: the light worker checks due schedules every minute
    scheduler_enabled: bool = True
    scheduler_batch: int = 100
    # Alerts: needs_human jobs and per-site failure streaks -> webhook (Slack-compatible) and/or email
    alert_webhook_url: str | None = None
    alert_email_to: str | None = None  # comma-separated
    alert_email_from: str = "carstat@localhost"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = True
    alert_failure_streak: int = 3  # consecutive failed jobs on one site
    alert_cooldown_s: int = 3600  # one alert per site+kind per cooldown
    # Browser sessions (cuts Cloudflare latency): warm browsers per site, persistent profiles
    browser_sessions: bool = True
    browser_max_sessions: int = 4  # per worker process, least recently used closes first
    max_pages_cap: int = 100  # max_pages=0 ("all"): never follow more pages than this per job
    browser_session_idle_s: int = 600
    # Wrong-data guards (carstat/quality): checks every listing before anything is stored
    min_match_rate: float = 0.6  # share of listed items that must match the query, else the run is held
    count_tolerance: float = 0.15  # scraped vs the result count the site shows (all pages read)
    require_site_confirmation: bool = True  # a site's new search route is held until a person approves it once
    # Optional AI second opinion on a new route (ScrapeGraphAI, `uv sync --extra judge`); local Ollama by default
    llm_judge: bool = False
    llm_judge_model: str = "ollama/llama3.1"
    llm_judge_base_url: str | None = "http://localhost:11434"
    llm_judge_api_key: str | None = None
    llm_judge_timeout_s: float = 180
    golden_file: Path | None = None  # saved test queries; default <home>/golden.json

    @field_validator("llm_fallback_models", mode="before")
    @classmethod
    def _models_list(cls, v: object) -> object:
        if not isinstance(v, str):
            return v
        return json.loads(v) if v.lstrip().startswith("[") else [m.strip() for m in v.split(",") if m.strip()]

    @property
    def browser_task_timeout_s(self) -> int:
        """A browser job may first set its site up."""
        return self.browser_job_timeout_s + (self.onboarding_timeout_s if self.recipes and self.onboarding else 0)

    @property
    def reprobe_after(self) -> timedelta:
        return timedelta(days=self.reprobe_after_days)

    @property
    def profiles_file(self) -> Path:
        return self.home / "profiles.json"

    @property
    def adaptive_db(self) -> Path:
        return self.home / "adaptive.db"


def get_settings() -> Settings:
    s = Settings()
    s.home.mkdir(parents=True, exist_ok=True)
    return s
