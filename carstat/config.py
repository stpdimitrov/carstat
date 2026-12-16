"""Settings from env vars (prefix CARSTAT_)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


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
    proxy: str | None = None
    headless: bool = True
    # Storage
    database_url: str = "postgresql+psycopg://carstat:carstat@localhost:5432/carstat"
    store_raw_bodies: bool = True
    # Normalizer
    llm_extraction: bool = False  # pluggable LLM extractor, off by default
    # Extra schema/site-mapping plugin modules, comma-separated (read by normalize.registry at load)
    plugins: str = ""
    # Router
    reprobe_after_days: int = 7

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
