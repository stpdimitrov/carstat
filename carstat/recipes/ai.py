"""A small client for the setup model: Anthropic's Messages API, or a gateway that speaks it (OpenRouter)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from carstat.config import Settings

log = logging.getLogger(__name__)
Message = dict[str, str]
WAITS_S = (0.0, 20.0, 60.0)  # before each round over the models
ANSWER_S = 240  # longest wait for one whole answer


class AIError(RuntimeError):
    """No model gave an answer."""


class AI(Protocol):
    async def ask(self, system: str, messages: Sequence[Message]) -> str: ...


def is_free(model: str) -> bool:
    return model.endswith(":free") or model == "openrouter/free"


def _reason(data: object) -> str:
    """The server's own words: which limit was hit matters (a minute's or the day's)."""
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return ""
    meta = err.get("metadata")
    raw = meta.get("raw") if isinstance(meta, dict) else None
    return " ".join(f"{err.get('message') or ''} {raw or ''}".split())[:200]


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    models: set[str] = field(default_factory=set)


class MessagesAI:
    def __init__(self, s: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not s.llm_api_key:
            raise AIError("no model key: set CARSTAT_LLM_API_KEY (and CARSTAT_LLM_BASE_URL for OpenRouter)")
        base = (s.llm_base_url or "https://api.anthropic.com").rstrip("/")
        ours = (urlsplit(base).hostname or "").endswith("anthropic.com")
        auth = {"x-api-key": s.llm_api_key} if ours else {"Authorization": f"Bearer {s.llm_api_key}"}
        self.url = f"{base}/v1/messages"
        self.models = list(dict.fromkeys([s.llm_model, *s.llm_fallback_models]))
        if s.llm_free_only:
            self.models = [m for m in self.models if is_free(m)]
            if not self.models:
                raise AIError("CARSTAT_LLM_FREE_ONLY is on and no model in the settings is a :free one")
        self.usage = Usage()
        self.client = httpx.AsyncClient(
            headers={**auth, "anthropic-version": "2023-06-01"}, timeout=180, transport=transport
        )

    async def ask(self, system: str, messages: Sequence[Message]) -> str:
        why: dict[str, str] = {}
        models = list(self.models)
        for wait in WAITS_S:
            await asyncio.sleep(wait)
            for model in list(models):
                body = {"model": model, "max_tokens": 8000, "system": system, "messages": list(messages)}
                t = time.monotonic()
                try:
                    async with asyncio.timeout(ANSWER_S):  # httpx only limits each pause
                        r = await self.client.post(self.url, json=body)
                except (httpx.HTTPError, TimeoutError) as e:
                    why[model] = type(e).__name__
                    log.warning("model %s: %s after %.0f s", model, why[model], time.monotonic() - t)
                    continue
                if r.status_code in (401, 402, 403):
                    raise AIError(f"the model server refused the key or the account ({r.status_code})")
                try:
                    data = r.json()
                    text = "".join(b.get("text") or "" for b in data.get("content") or [])
                except (ValueError, AttributeError):
                    data, text = {}, ""
                if r.status_code == 200 and text.strip():
                    used = data.get("usage") or {}
                    self.usage.calls += 1
                    self.usage.input_tokens += int(used.get("input_tokens") or 0)
                    self.usage.output_tokens += int(used.get("output_tokens") or 0)
                    self.usage.models.add(str(data.get("model") or model))
                    self.models = [model, *(m for m in self.models if m != model)]  # stay with what works
                    log.info("model %s answered in %.0f s", model, time.monotonic() - t)
                    return text
                why[model] = f"HTTP {r.status_code} {_reason(data)}".strip() if r.status_code != 200 else "empty answer"
                log.warning("model %s: %s", model, why[model])
                if "per-day" in why[model]:  # the account's daily allowance: no other model or wait helps
                    raise AIError(f"the daily allowance is used up: {why[model]}")
                if r.status_code in (400, 404, 422):  # retired, or it can't take this request
                    models.remove(model)
        raise AIError("no model answered: " + "; ".join(f"{m} {w}" for m, w in why.items()))

    async def aclose(self) -> None:
        await self.client.aclose()
