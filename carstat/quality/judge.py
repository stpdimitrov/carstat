"""Optional AI second opinion on a new site route, via ScrapeGraphAI (MIT; local Ollama by default).

Runs once per new route, on the page Carstat already fetched (no second request to the site), and asks:
is this the result list for the query, do the entries match it, how many results does the page say it has.
Its answer is attached to the held job for the person who approves it; it never approves anything itself.
Bulk scraping stays on Scrapling: this runs only when a route is new.

Turn on with CARSTAT_LLM_JUDGE=true after `uv sync --extra judge` and `ollama pull llama3.1`
(or CARSTAT_LLM_JUDGE_MODEL=openai/gpt-4o-mini + CARSTAT_LLM_JUDGE_API_KEY).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from carstat.config import Settings
from carstat.extract.items import decode_html

log = logging.getLogger("carstat.judge")

MAX_HTML = 300_000

PROMPT = (
    "This page should be the list of search results for: {query}. Answer only as JSON with these keys: "
    '"is_result_list" (true if the main content is a list of entries returned for that search; false for a '
    "home page, a category overview, a sign-in or captcha page, or unrelated entries), "
    '"matches_query" (true if most listed entries match the search), '
    '"shown_total" (the number of results the page says it found, or null), '
    '"examples" (titles of up to 5 listed entries), "why" (one short sentence).'
)


def _config(s: Settings) -> dict[str, Any]:
    llm: dict[str, Any] = {"model": s.llm_judge_model, "temperature": 0, "model_tokens": 8192}
    if s.llm_judge_model.startswith("ollama/"):
        llm["format"] = "json"
        if s.llm_judge_base_url:
            llm["base_url"] = s.llm_judge_base_url
    elif s.llm_judge_api_key:
        llm["api_key"] = s.llm_judge_api_key
    return {"llm": llm, "verbose": False, "headless": True}


def _run(prompt: str, html: str, config: dict[str, Any]) -> Any:
    from scrapegraphai.graphs import SmartScraperGraph  # optional extra

    return SmartScraperGraph(prompt=prompt, source=html, config=config).run()


def _parse(out: Any) -> dict[str, Any]:
    if isinstance(out, str):
        try:
            out = json.loads(out)
        except ValueError:
            return {"error": f"unreadable answer: {out[:200]}"}
    if isinstance(out, dict) and isinstance(out.get("content"), (dict, str)) and "is_result_list" not in out:
        return _parse(out["content"])
    if not isinstance(out, dict):
        return {"error": f"unexpected answer: {str(out)[:200]}"}
    total = out.get("shown_total")
    return {
        "is_result_list": bool(out.get("is_result_list")),
        "matches_query": bool(out.get("matches_query")),
        "shown_total": total if isinstance(total, int) else None,
        "examples": [str(x) for x in out.get("examples") or []][:5],
        "why": str(out.get("why") or "")[:300],
    }


async def judge(raw: bytes | str | None, query: str, settings: Settings) -> dict[str, Any] | None:
    """The model's verdict on one page, or None when the judge is off. Errors come back as {"error": ...}."""
    if not settings.llm_judge or not raw:
        return None
    html = decode_html(raw)[:MAX_HTML]
    try:
        out = await asyncio.wait_for(
            asyncio.to_thread(_run, PROMPT.format(query=query), html, _config(settings)),
            timeout=settings.llm_judge_timeout_s,
        )
    except ImportError:
        return {"error": "scrapegraphai is not installed: uv sync --extra judge"}
    except Exception as e:  # the judge is advice: it must never fail a job
        log.warning("judge failed: %s", e)
        return {"error": f"{type(e).__name__}: {e}"[:300]}
    return {"model": settings.llm_judge_model, **_parse(out)}


def disagrees(verdict: dict[str, Any] | None) -> str | None:
    """A reason to show the reviewer when the judge thinks the page is wrong."""
    if not verdict or "error" in verdict:
        return None
    if not verdict.get("is_result_list"):
        return f"AI judge: not a result list for the query ({verdict.get('why') or 'no reason given'})"
    if not verdict.get("matches_query"):
        return f"AI judge: most entries don't match the query ({verdict.get('why') or 'no reason given'})"
    return None
