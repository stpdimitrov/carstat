"""Claude as the fallback reader: one call per page layout, its CSS recipe reused without it afterwards.

Two calls, both structured outputs (typed, validated by the SDK):
  read_listing   compacted page -> is it a listing, its entries (typed), and a CSS recipe for them
  pick_listing   a site's links -> addresses that list what the words ask for (navigation)

Token use is recorded per site (USAGE) for the cost report. Tests swap the client with set_llm().
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from carstat.config import get_settings

log = logging.getLogger(__name__)


class Pair(BaseModel):
    name: str = Field(description="the field's label as the page names it, or a short english name")
    value: str


class Entry(BaseModel):
    title: str = Field(description="the entry's own name as the page shows it, never a price, badge or button")
    url: str = Field(description="href of the link that opens this entry's own page, exactly as in the page")
    price: str | None = None
    date: str | None = None
    location: str | None = None
    fields: list[Pair] = Field(default_factory=list, description="the entry's other facts shown on the card")
    kind: str = Field(
        default="entry",
        description="entry (one of the items the list is about); ad (sponsored, promoted, lease or finance "
        "offer); other (a different kind of item than the list's main items, e.g. an accessory)",
    )


class Selector(BaseModel):
    name: str
    css: str


class RecipeOut(BaseModel):
    card: str = Field(description="CSS selector matching every entry's card element, and nothing else")
    title: str = Field(description="CSS selector, relative to the card, of the element holding the name")
    url: str = Field(description="CSS selector, relative to the card, of the <a> opening the entry ('' = card)")
    price: str | None = None
    date: str | None = None
    location: str | None = None
    fields: list[Selector] = Field(default_factory=list, description="other facts: name + relative selector")


class ListingRead(BaseModel):
    is_listing: bool = Field(description="true if the page lists several items (search results, a category)")
    entries: list[Entry] = Field(default_factory=list)
    recipe: RecipeOut | None = None


class Picked(BaseModel):
    urls: list[str] = Field(default_factory=list, description="best first, at most 3, absolute or as written")
    template: str | None = Field(
        default=None, description="the same address with {query} where the words go, if the site has such a form"
    )


_READ_SYSTEM = """You read web pages for a scraper. The user message holds one page, compacted: tags with \
their id/class/href/alt attributes and short texts. Decide whether the page lists several items (search \
results or a category listing). If it does, return every entry of the main list in page order (at most 60), \
and a CSS recipe that selects those same entries. Rules:
- title is the entry's own name (for goods: brand, model, version). Never a price, a badge, a logo text \
or a button label ("Save", "Compare", "Forhandlerlogo").
- url is the href of the link that opens the entry's own detail page, copied exactly. Not a modal, help \
page, dealer page, image or a link to another site. If an entry has no such link, leave it out.
- fields: the other facts each card shows (for example year, size, condition), with the page's labels.
- kind: entry for the items the list is about; ad for sponsored, lease or finance offers; other for a \
different kind of item mixed into the list.
- recipe selectors must work with lxml cssselect (CSS3; no :has, no :contains). Prefer stable class names \
and data-testid over positions. card must match only entries of the main list.
- If the page is not a listing, return is_listing=false and no entries."""

_PICK_SYSTEM = """You help a scraper navigate a website. Given the site's links and forms, return the \
addresses most likely to list items for sale that match the words, best first. You may build an address \
from a pattern the links show (for example replace a make or model slug). Only addresses on this site."""


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    paid_input: int = 0  # tokens billed by Anthropic (a gateway's free models cost nothing here)
    paid_output: int = 0
    models: set[str] = field(default_factory=set)  # the models that actually answered

    def cost(self) -> float:
        s = get_settings()
        return (self.paid_input * s.llm_price_in_per_mtok + self.paid_output * s.llm_price_out_per_mtok) / 1e6

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "usd": round(self.cost(), 5),
            "models": sorted(self.models),
        }


USAGE: dict[str, Usage] = defaultdict(Usage)


class LLM(Protocol):
    async def read_listing(self, page: str, base_url: str) -> tuple[ListingRead, int, int]: ...
    async def pick_listing(self, links: str, site: str, words: str) -> tuple[Picked, int, int]: ...


_JSON_ONLY = """

Answer with one JSON object only, no prose and no code fence, matching this JSON schema:
"""


class UnusableAnswer(RuntimeError):
    """A model answered, but not in the shape asked for."""


def _detail(e: BaseException) -> str:
    """The provider's own words for an error (OpenRouter puts the upstream reason in metadata.raw)."""
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        meta = err.get("metadata") if isinstance(err, dict) else None
        raw = meta.get("raw") if isinstance(meta, dict) else None
        msg = err.get("message") if isinstance(err, dict) else None
        return f"{msg or ''} {raw or ''}".strip()[:300] or str(e)[:300]
    return str(e)[:300]


def _retry_after(e: Exception, cap: float) -> float:
    resp = getattr(e, "response", None)
    try:
        value = float(resp.headers.get("retry-after")) if resp is not None else cap
    except (TypeError, ValueError):
        value = cap
    return max(0.0, min(value, cap))


# OpenRouter's free models, tried in order (ids from its free-models list, Dec 2026); the last one lets
# OpenRouter pick any free model. A missing or unusable model falls through to the next.
OPENROUTER_FREE_CHAIN = (
    "z-ai/glm-5.3:free",
    "prime-intellect/intellect-4:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "openrouter/free",
)


def is_free(model: str) -> bool:
    return model.endswith(":free") or model == "openrouter/free"


def _json_in(text: str) -> str:
    """The JSON object in a model's text answer (a fence or a sentence around it is dropped)."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start = text.find("{")
    return text[start:] if start > 0 else text


class ClaudeLLM:
    """Anthropic's Messages API, or a gateway that speaks it (CARSTAT_LLM_BASE_URL)."""

    def __init__(self) -> None:
        import anthropic

        self.s = get_settings()
        if self.s.llm_free_only and not is_free(self.s.llm_model):
            raise ValueError(f"CARSTAT_LLM_FREE_ONLY is on and {self.s.llm_model} is not a :free model")
        kw: dict[str, Any] = {}
        if self.s.llm_base_url:
            kw["base_url"] = self.s.llm_base_url
        host = urlsplit(self.s.llm_base_url or "").hostname or ""
        self.gateway = bool(host) and not host.endswith("anthropic.com")  # other models, no billing here
        if self.s.llm_api_key:
            # gateways (OpenRouter, FreeLLMAPI) take the key as a Bearer token
            kw["auth_token" if self.gateway else "api_key"] = self.s.llm_api_key
        self.client = anthropic.AsyncAnthropic(max_retries=1, **kw)
        fallbacks = list(self.s.llm_fallback_models)
        if not fallbacks and self.s.llm_free_only and "openrouter.ai" in (self.s.llm_base_url or ""):
            fallbacks = list(OPENROUTER_FREE_CHAIN)
        models = [self.s.llm_model, *(m for m in fallbacks if m != self.s.llm_model)]
        self.models = [m for m in models if is_free(m)] if self.s.llm_free_only else models
        self.cool: dict[str, float] = {}  # model -> monotonic time it may be asked again
        if not self.s.llm_base_url:
            host = urlsplit(str(self.client.base_url)).hostname or ""
            self.gateway = not host.endswith("anthropic.com")
        self.paid = not self.gateway
        self.last_model: str | None = None

    async def _parse(self, system: str, user: str, out: type[BaseModel], max_tokens: int) -> tuple[Any, int, int]:
        """One answer, from the first model that isn't rate-limited: each gets one wait-and-retry on a 429."""
        import anthropic

        last: Exception | None = None
        now = time.monotonic()
        ready = [m for m in self.models if self.cool.get(m, 0) <= now] or self.models
        for model in ready:
            for attempt in range(2):
                try:
                    if self.gateway:
                        return await self._parse_text(model, system, user, out, max_tokens)
                    return await self._parse_claude(model, system, user, out, max_tokens)
                except (anthropic.RateLimitError, anthropic.InternalServerError) as e:
                    last = e
                    wait = _retry_after(e, self.s.llm_rate_limit_wait_s)
                    log.warning("%s on %s (try %d): %s", type(e).__name__, model, attempt + 1, _detail(e))
                    if attempt == 0 and wait > 0:
                        await asyncio.sleep(wait)
                    if attempt == 1:  # still limited: skip it for a few minutes, go to the next one
                        self.cool[model] = time.monotonic() + 300
                except (anthropic.NotFoundError, anthropic.BadRequestError, anthropic.UnprocessableEntityError) as e:
                    # a retired model, or one that rejects the request's format: the next one
                    if "credit" in str(e).lower() or "billing" in str(e).lower():
                        raise
                    last = e
                    log.warning("model %s refused the request: %s", model, _detail(e))
                    break
                except UnusableAnswer as e:  # no valid JSON after its retry: the next model
                    last = e
                    log.warning("%s", e)
                    break
        assert last is not None
        raise last

    async def _parse_claude(
        self, model: str, system: str, user: str, out: type[BaseModel], max_tokens: int
    ) -> tuple[Any, int, int]:
        resp = await self.client.messages.parse(
            model=model,
            max_tokens=max_tokens,
            system=system,
            output_config=cast(Any, {"effort": self.s.llm_effort}),
            messages=[{"role": "user", "content": user}],
            output_format=out,
        )
        self.last_model = resp.model
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            raise RuntimeError(f"no answer from the model ({resp.stop_reason})")
        return resp.parsed_output, resp.usage.input_tokens, resp.usage.output_tokens

    async def _parse_text(
        self, model: str, system: str, user: str, out: type[BaseModel], max_tokens: int
    ) -> tuple[Any, int, int]:
        """A gateway's model may not honour structured outputs: ask for JSON, validate it, one retry."""
        system = system + _JSON_ONLY + json.dumps(out.model_json_schema())
        messages: list[Any] = [{"role": "user", "content": user}]
        i = o = 0
        for attempt in range(2):
            resp = await self.client.messages.create(
                model=model, max_tokens=max_tokens, system=system, messages=messages
            )
            self.last_model = resp.model
            if self.s.llm_free_only and not is_free(str(resp.model)):
                log.warning("free-only: %s answered for %s", resp.model, model)
            i, o = i + resp.usage.input_tokens, o + resp.usage.output_tokens
            text = "".join(getattr(b, "text", "") for b in resp.content)
            try:
                return out.model_validate_json(_json_in(text)), i, o
            except ValueError as e:
                if attempt:
                    raise UnusableAnswer(f"{resp.model} gave no valid JSON: {str(e)[:120]}") from e
                messages += [
                    {"role": "assistant", "content": text or "{}"},
                    {"role": "user", "content": f"That was not valid JSON for the schema ({str(e)[:300]}). JSON only."},
                ]
        raise AssertionError("unreachable")

    async def read_listing(self, page: str, base_url: str) -> tuple[ListingRead, int, int]:
        user = f"Page address: {base_url}\n\n{page}"
        parsed, i, o = await self._parse(_READ_SYSTEM, user, ListingRead, 16_000)
        return parsed, i, o

    async def pick_listing(self, links: str, site: str, words: str) -> tuple[Picked, int, int]:
        user = f"Site: {site}\nWords: {words}\n\n{links}"
        parsed, i, o = await self._parse(_PICK_SYSTEM, user, Picked, 4_000)
        return parsed, i, o


_llm: LLM | None = None
_disabled: str | None = None


def set_llm(llm: LLM | None) -> None:
    """Swap the client (tests); None goes back to Claude."""
    global _llm, _disabled
    _llm, _disabled = llm, None


def ai_allowed(profile: Any = None) -> bool:
    """The AI mode switch: "onboard" calls the model only for a site that has never had a good run."""
    s = get_settings()
    if not s.extract_llm or s.ai_mode == "off":
        return False
    if s.ai_mode == "always":
        return True
    return profile is None or getattr(profile, "last_success_at", None) is None


def get_llm(profile: Any = None) -> LLM | None:
    """The client, or None when the model can't be used (AI mode, no `anthropic` package, no credentials)."""
    global _llm, _disabled
    if _disabled or not ai_allowed(profile):
        return None
    if _llm is None:
        try:
            _llm = ClaudeLLM()
        except Exception as e:  # ImportError, missing credentials
            _disabled = f"{type(e).__name__}: {e}"[:160] + ("" if isinstance(e, ValueError) else f"; {SIGN_IN_HINT}")
            log.warning("LLM extraction off: %s", _disabled)
            return None
    return _llm


SIGN_IN_HINT = (
    "run `ant auth login` or set ANTHROPIC_API_KEY (a gateway: CARSTAT_LLM_BASE_URL + CARSTAT_LLM_API_KEY), "
    "then `uv sync --extra llm`"
)


def off_reason(profile: Any = None) -> str | None:
    """Why the model is off, None when it is usable."""
    if _disabled:
        return _disabled
    s = get_settings()
    if not s.extract_llm or s.ai_mode == "off":
        return "AI mode off"
    if not ai_allowed(profile):
        return "AI mode onboard: site already onboarded"
    return None


def failed(e: BaseException) -> str:
    """Note a failed call. A sign-in, permission or billing failure turns the model off for the run, loudly."""
    global _disabled
    name, text = type(e).__name__, str(e).lower()
    if name in {"AuthenticationError", "PermissionDeniedError"} or "credential" in text:
        why = f"{name}: model sign-in failed; {SIGN_IN_HINT}"
    elif name == "RateLimitError" or " 429" in f" {text}":
        tried = ", ".join(getattr(_llm, "models", []) or [get_settings().llm_model])
        why = (
            f"{name}: rate-limited on every model tried ({tried}): {_detail(e)[:160]}; "
            "try later or add CARSTAT_LLM_FALLBACK_MODELS"
        )
    elif "credit balance" in text or "billing" in text or "insufficient credits" in text:
        why = f"{name}: the Anthropic account has no credit; add credit in the Claude Console (Plans & Billing)"
    else:
        return f"failed: {name}: {e}"[:200]
    if not _disabled:
        _disabled = why
        log.error("LLM extraction off: %s", why)
    return _disabled


def budget_left(site: str) -> bool:
    return USAGE[site].calls < get_settings().llm_calls_per_site


def record(site: str, i: int, o: int, client: Any = None) -> None:
    u = USAGE[site]
    u.calls += 1
    u.input_tokens += i
    u.output_tokens += o
    if getattr(client, "paid", True):
        u.paid_input += i
        u.paid_output += o
    if model := getattr(client, "last_model", None):
        u.models.add(str(model))
