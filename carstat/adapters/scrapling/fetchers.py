"""Scrapling adapters: HTTP (Fetcher), BROWSER and STEALTH (StealthyFetcher).

Scrapling 0.5 removed DynamicFetcher: StealthyFetcher is its only browser fetcher. BROWSER = StealthyFetcher
with defaults (renders JS); STEALTH = the same plus solve_cloudflare, canvas noise,
WebRTC lock and a Google referer.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from carstat.adapters.scrapling.sessions import BrowserSessions
from carstat.config import Settings
from carstat.core.block_detector import Verdict, detect
from carstat.core.models import AdapterResult, FetchRequest, Outcome, Route
from carstat.core.router.profiles import SiteProfile
from carstat.extract.html import extract_page

_VERDICT_TO_OUTCOME = {
    Verdict.OK: Outcome.OK,
    Verdict.BLOCKED: Outcome.BLOCKED,
    Verdict.NEEDS_JS: Outcome.NEEDS_JS,
    Verdict.EMPTY: Outcome.EMPTY,
}


def _selectors(req: FetchRequest, profile: SiteProfile | None) -> dict[str, str]:
    return req.selectors or (profile.selectors if profile else {})


class _ScraplingBase:
    route: Route
    rendered = False

    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def skip_reason(self, req: FetchRequest, profile: SiteProfile | None) -> str | None:
        return None if req.url else "needs a URL"

    def _selector_config(self, url: str) -> dict[str, Any]:
        return {"adaptive": True, "storage_args": {"storage_file": str(self.s.adaptive_db), "url": url}}

    async def _get(self, req: FetchRequest) -> Any:
        raise NotImplementedError

    async def run(self, req: FetchRequest, profile: SiteProfile | None) -> AdapterResult:
        assert req.url
        try:
            page = await self._get(req)
        except Exception as e:
            return AdapterResult(outcome=Outcome.FAILED, detail=f"{type(e).__name__}: {e}"[:500])
        body: bytes = page.body or b""
        headers = {str(k): str(v) for k, v in (page.headers or {}).items()}
        data, hits = extract_page(page, _selectors(req, profile))
        d = detect(page.status, body, headers, rendered=self.rendered, expected_hits=hits)
        return AdapterResult(
            outcome=_VERDICT_TO_OUTCOME[d.verdict],
            detail=d.reason,
            status_code=page.status,
            final_url=str(page.url),
            content_type=headers.get("content-type") or headers.get("Content-Type"),
            raw=body,
            data=data,
        )


class HttpAdapter(_ScraplingBase):
    route = Route.HTTP

    async def _get(self, req: FetchRequest) -> Any:
        from scrapling.fetchers import AsyncFetcher

        assert req.url
        if req.form is not None and req.form.method == "post":
            from urllib.parse import urlencode

            return await AsyncFetcher.post(
                req.url,
                data=urlencode(req.form.fields, encoding=req.form.encoding, errors="replace"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": req.form.page},
                impersonate="chrome",
                stealthy_headers=True,
                timeout=self.s.http_timeout_s,
                proxy=self.s.proxy,
                retries=1,
                selector_config=self._selector_config(req.url),
            )
        return await AsyncFetcher.get(
            req.url,
            impersonate="chrome",
            stealthy_headers=True,
            timeout=self.s.http_timeout_s,
            proxy=self.s.proxy,
            retries=1,
            selector_config=self._selector_config(req.url),
        )


def landed_elsewhere(wanted: str, final: str) -> bool:
    """Different path, or the query string was dropped/changed (scheme, host case and trailing / ignored)."""
    w, f = urlsplit(wanted), urlsplit(final)
    return w.path.rstrip("/") != f.path.rstrip("/") or (bool(w.query) and w.query != f.query)


_FILL_JS = """
(a) => {
  const norm = (s) => (s || "").toLowerCase().replace(/\\(\\s*[\\d\\s]+\\)\\s*$/, "").replace(/\\s+/g, " ").trim();
  const form = document.querySelectorAll("form")[a.index];
  if (!form) return [];
  const fire = (el) => ["input", "change"].forEach((t) => el.dispatchEvent(new Event(t, { bubbles: true })));
  if (a.fields) {
    for (const [name, value] of a.fields) {
      const el = form.elements.namedItem(name);
      if (!el || el.type === "hidden") continue;
      if (el.length !== undefined && el.tagName !== "SELECT") {  // radio group
        for (const r of el) { if (r.value === value) r.checked = true; }
        continue;
      }
      el.value = value; fire(el);
    }
    return [];
  }
  // second pass: selects filled in by the page after a change (dependent lists): place the remaining words
  let left = a.words.slice();
  for (const sel of form.querySelectorAll("select")) {
    if (sel.selectedIndex > 0 || !left.length) continue;
    for (let n = Math.min(3, left.length); n > 0; n--) {
      let hit = null;
      for (let i = 0; i + n <= left.length && !hit; i++) {
        const want = left.slice(i, i + n).join(" ");
        const opt = [...sel.options].find((o) => norm(o.text) === want);
        if (opt) hit = [i, opt];
      }
      if (hit) { sel.value = hit[1].value; fire(sel); left.splice(hit[0], n); break; }
    }
  }
  return left;
}
"""


def _submit_form(form: Any) -> Any:
    """page_action: set the fields on the page's real form, place leftover words in lists the page fills in
    after a change, then submit as a person would (the browser applies the form's own encoding)."""

    async def act(page: Any) -> None:
        await page.evaluate(_FILL_JS, {"index": form.index, "fields": form.fields})
        if form.words:
            await page.wait_for_timeout(1200)
            await page.evaluate(_FILL_JS, {"index": form.index, "fields": None, "words": form.words})
            await page.wait_for_timeout(300)
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=30_000):
            await page.evaluate(
                "(i) => { const f = document.querySelectorAll('form')[i];"
                " const b = f.querySelector('[type=submit],button:not([type=button])');"
                " if (f.requestSubmit) { try { b ? f.requestSubmit(b) : f.requestSubmit(); return; } catch (e) {} }"
                " f.submit(); }",
                form.index,
            )
        await page.wait_for_load_state("networkidle", timeout=15_000)

    return act


_SESSION_LEVEL = {"headless", "hide_canvas", "block_webrtc", "proxy"}


class BrowserAdapter(_ScraplingBase):
    route = Route.BROWSER
    rendered = True

    def __init__(self, settings: Settings, sessions: BrowserSessions | None = None) -> None:
        super().__init__(settings)
        self.sessions = sessions  # warm per-site browsers; None = one-shot browser per page

    def _browser_kwargs(self, req: FetchRequest) -> dict[str, Any]:
        assert req.url
        kw: dict[str, Any] = {
            "headless": self.s.headless,
            "network_idle": True,
            "timeout": self.s.browser_timeout_ms,
            "selector_config": self._selector_config(req.url),
        }
        if req.wait_selector:
            kw["wait_selector"] = req.wait_selector
        if self.s.proxy:
            kw["proxy"] = self.s.proxy
        return kw

    async def _get(self, req: FetchRequest) -> Any:
        assert req.url
        kw = self._browser_kwargs(req)
        url = req.url
        if req.form is not None:  # open the page with the form, fill it like a person would, submit
            url, kw["page_action"] = req.form.page, _submit_form(req.form)
        if self.sessions is None:
            from scrapling.fetchers import StealthyFetcher

            return await StealthyFetcher.async_fetch(url, **kw)
        site = req.domain or "_"
        kw = {k: v for k, v in kw.items() if k not in _SESSION_LEVEL}
        page = await self.sessions.fetch(site, url, **kw)
        if req.form is not None:
            return page
        if kw.get("solve_cloudflare") and landed_elsewhere(req.url, str(page.url)):
            # A challenge can hand back the site's landing page instead of the URL asked for. The session
            # now holds the clearance cookie, so open the target again (no challenge this time).
            page = await self.sessions.fetch(site, req.url, **kw)
        return page


class StealthAdapter(BrowserAdapter):
    route = Route.STEALTH

    def _browser_kwargs(self, req: FetchRequest) -> dict[str, Any]:
        kw = super()._browser_kwargs(req)
        kw.update(solve_cloudflare=True, hide_canvas=True, block_webrtc=True, google_search=True)
        # Scrapling's solver waits for network idle (with the page timeout) before and after clicking the
        # widget. Without the pre-solve idle wait it clicks before the widget is ready and retries after
        # a ~timeout stall; with it, it solves in one pass. So keep network_idle and cap every wait by
        # a short page timeout instead (each stall costs at most `timeout`).
        kw.update(network_idle=True, load_dom=True)
        kw["timeout"] = 30_000
        return kw
