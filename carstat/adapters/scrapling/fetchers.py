"""Scrapling adapters: HTTP (Fetcher), BROWSER and STEALTH (StealthyFetcher).

Scrapling 0.5 removed DynamicFetcher: StealthyFetcher is its only browser fetcher. BROWSER = StealthyFetcher
with defaults (renders JS); STEALTH = the same plus solve_cloudflare, canvas noise,
WebRTC lock and a Google referer.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import re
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
        selectors = _selectors(req, profile)
        v2 = self.s.extract_engine == "v2" and not selectors
        data, hits = extract_page(page, selectors, find_items=not v2)
        if v2 and body:
            data, meta = await _extract_v2(data, body, str(page.url or req.url), profile)
        else:
            meta = {}
        d = detect(page.status, body, headers, rendered=self.rendered, expected_hits=hits)
        outcome, detail = _VERDICT_TO_OUTCOME[d.verdict], d.reason
        if consent_page(req.url, str(page.url)):
            # the site sent us to its consent page: a browser accepts it; still there after that, it's a wall
            outcome = Outcome.BLOCKED if self.rendered else Outcome.NEEDS_JS
            detail = "consent page"
        return AdapterResult(
            outcome=outcome,
            detail=detail,
            status_code=page.status,
            final_url=str(page.url),
            content_type=headers.get("content-type") or headers.get("Content-Type"),
            raw=body,
            data=data,
            meta=meta,
        )


async def _extract_v2(
    data: dict[str, Any], body: bytes, url: str, profile: SiteProfile | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extraction engine v2 (carstat.extract.v2): items, other valid lists, and how they were found."""
    from carstat.extract import v2

    got = await v2.extract(body, url, profile, json_calls=_JSON_SINK.get())
    data = {**data, "extract": got["extract"]}
    if got["items"]:
        data["items"] = got["items"]
    meta: dict[str, Any] = {"extract": got["extract"]}
    if got["lists"]:
        meta["data_lists"] = [{"items": x} for x in got["lists"]]
    if got.get("data_call"):
        meta["data_call"] = got["data_call"]
    return data, meta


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


def consent_page(wanted: str, final: str) -> bool:
    """The request ended on a consent page (on another host, or a consent path) instead of the page asked."""
    w, f = urlsplit(wanted), urlsplit(final)
    if not f.hostname or (f.hostname == w.hostname and f.path == w.path):
        return False
    return bool(_CONSENT_URL.search(f"{f.hostname}{f.path}")) and not _CONSENT_URL.search(f"{w.hostname}{w.path}")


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


# The page's search box: a search-typed or search-named text input, visible, scored like a person would look
_FIND_BOX_JS = """
(opened) => {
  const words = new RegExp("search|such|recherch|busca|ricerc|cerca|szuk|zoek|sök|haku|hled|търс|поиск|arama"
    + "|find|keyword|query|look|what|wonach|was |czego|co |какво|que ", "i");
  const notQuery = new RegExp("mail|password|user|login|postcode|zip|phone|location|city|place|address"
    + "|region|ort\\b|stadt|plz|град|населено|miejscow|lieu|ville|ubicac|where|wo ", "i");
  const seen = (el) => { const r = el.getBoundingClientRect(); return r.width > 40 && r.height > 10 &&
    getComputedStyle(el).visibility !== "hidden" && getComputedStyle(el).display !== "none"; };
  const labelOf = (el) => {
    const byFor = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
    const wrap = el.closest("label");
    const by = (el.getAttribute("aria-labelledby") || "").split(/\\s+/).map((i) => document.getElementById(i));
    return [byFor, wrap, ...by].filter(Boolean).map((x) => x.textContent || "").join(" ");
  };
  let best = null, bestScore = 0;
  for (const el of document.querySelectorAll("input, textarea, [role=searchbox], [role=combobox]")) {
    const type = (el.getAttribute("type") || "text").toLowerCase();
    if (!["text", "search", ""].includes(type) || el.disabled || el.readOnly || !seen(el)) continue;
    const form = el.closest("form");
    const named = [el.name, el.id, el.placeholder, el.getAttribute("aria-label"), el.title, labelOf(el)].join(" ");
    const hint = [named, el.className, form ? (form.getAttribute("role") || "") + " " + form.id
                  + " " + (form.getAttribute("action") || "") : ""].join(" ");
    if (notQuery.test(named)) continue;
    let score = (type === "search" ? 3 : 0) + (el.getAttribute("role") === "searchbox" ? 3 : 0);
    score += words.test(named) ? 3 : words.test(hint) ? 2 : 0;
    score += el.getBoundingClientRect().top < 400 ? 1 : 0;  // the site's own search sits in its header
    score += opened && !el.hasAttribute("data-carstat-shown") ? 2 : 0;  // what the search button revealed
    if (score > bestScore) { best = el; bestScore = score; }
  }
  if (!best || bestScore < 2) return false;
  document.querySelectorAll("[data-carstat-box]").forEach((e) => e.removeAttribute("data-carstat-box"));
  best.setAttribute("data-carstat-box", "1");
  return true;
}
"""

# a search box behind a button (a magnifier icon that opens it): click the button, then look again
_OPEN_BOX_JS = """
() => {
  const words = /search|such|recherch|busca|cerca|szuk|zoek|sök|haku|hled|търс|поиск|arama|find/i;
  for (const el of document.querySelectorAll("input, textarea")) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) el.setAttribute("data-carstat-shown", "1");
  }
  for (const el of document.querySelectorAll("button, a, [role=button], summary")) {
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8 || r.top > 400) continue;
    const hint = [el.getAttribute("aria-label"), el.title, el.className, el.id,
                  (el.textContent || "").trim().slice(0, 30)].join(" ");
    const href = el.getAttribute("href") || "";
    if (words.test(hint) && (!href || href.startsWith("#") || href.startsWith("javascript"))) {
      el.click();
      return true;
    }
  }
  return false;
}
"""

# the site's own lists (a form of dropdowns, no free-text box): choose the options that name the words,
# one list at a time; a chosen option can fill the next list (models after the make)
_PICK_OPTIONS_JS = """
(words) => {
  const norm = (t) => (t || "").toLowerCase().replace(/\\s+/g, " ").trim();
  const left = words.filter((w) => !document.querySelector(`[data-carstat-picked="${CSS.escape(w)}"]`));
  for (const sel of document.querySelectorAll("select")) {
    if (sel.disabled || sel.hasAttribute("data-carstat-picked")) continue;
    for (const opt of sel.options) {
      const text = norm(opt.textContent);
      const w = left.find((x) => text === x || text.split(/[\\s\\-\\/]+/).includes(x));
      if (!w || !opt.value) continue;
      sel.value = opt.value;
      sel.setAttribute("data-carstat-picked", w);
      sel.dispatchEvent(new Event("input", { bubbles: true }));
      sel.dispatchEvent(new Event("change", { bubbles: true }));
      return w;
    }
  }
  return null;
}
"""

# submit the form the chosen lists sit in (its own button, as a person would)
_SUBMIT_PICKED_JS = """
() => {
  const sel = document.querySelector("[data-carstat-picked]");
  const form = sel && sel.closest("form");
  if (!form) return false;
  const btn = form.querySelector("button[type=submit], input[type=submit], button:not([type])");
  if (btn) btn.click(); else if (form.requestSubmit) form.requestSubmit(); else form.submit();
  return true;
}
"""


async def _settle(page: Any, before: str) -> None:
    with contextlib.suppress(Exception):  # some sites search in place: the results still render
        await page.wait_for_url(lambda u: u != before, timeout=10_000)
    with contextlib.suppress(Exception):
        await page.wait_for_load_state("domcontentloaded", timeout=10_000)
    with contextlib.suppress(Exception):
        await page.wait_for_load_state("networkidle", timeout=5_000)


async def _pick_options(page: Any, query: str) -> bool:
    """Choose the dropdown options that name the query's words and submit their form."""
    words = [w for w in query.lower().split() if w]
    picked = 0
    for _ in range(len(words)):
        if not await page.evaluate(_PICK_OPTIONS_JS, words):
            break
        picked += 1
        with contextlib.suppress(Exception):  # the next list fills from the server
            await page.wait_for_load_state("networkidle", timeout=4_000)
        await page.wait_for_timeout(300)
    if not picked:
        return False
    before = page.url
    if not await page.evaluate(_SUBMIT_PICKED_JS):
        return False
    await _settle(page, before)
    return True


# a cookie/consent dialog (the page's own, a CMP in a frame, or a consent page the site redirects to):
# accept it as a person would, so the page under it can be read and searched
_CONSENT_JS = """
() => {
  const yes = new RegExp("^(?:accept(?: all| all cookies| cookies)?|allow all(?: cookies)?|agree(?: and close)?|i agree"
    + "|got it|ok(?:ay)?|souhlasím|souhlasit|přijmout(?: vše)?|prijať(?: všetko)?|súhlasím|alle akzeptieren|akzeptieren"
    + "|zustimmen|alle zulassen|einverstanden|tout accepter|accepter(?: et fermer| tout)?|j'accepte|aceptar(?: todo)?"
    + "|acepto|accetta(?: tutto)?|accetto|zgadzam się|akceptuję|akceptuj(?: wszystko)?|akkoord|accepteren"
    + "|alles accepteren|accepter alle|godkend(?: alle)?|tillad alle|godta alle|acceptera alla|hyväksy kaikki"
    + "|приемам|съгласен съм|приемам всички|elfogadom|összes elfogadása|принять(?: все)?|прийняти(?: все)?"
    + "|aceitar(?: tudo)?|kabul et)\\W*$", "i");
  const els = document.querySelectorAll("button, [role=button], a, input[type=submit], input[type=button]");
  for (const el of els) {
    const t = (el.innerText || el.value || el.getAttribute("aria-label") || "").trim().replace(/\\s+/g, " ");
    const r = el.getBoundingClientRect();
    if (t.length > 40 || r.width < 4 || r.height < 4 || !yes.test(t)) continue;
    el.click();
    return true;
  }
  return false;
}
"""
_CONSENT_URL = re.compile(r"consent|souhlas|zustimmung|einwilligung|gdpr|cookie|privacy|\bcmp\b|cmp\.", re.I)


async def _accept_consent(page: Any) -> bool:
    """Click the accept button of a consent dialog in the page or any of its frames (one click)."""
    for frame in list(page.frames):
        try:
            if await frame.evaluate(_CONSENT_JS):
                with contextlib.suppress(Exception):
                    await page.wait_for_url(lambda u, before=page.url: u != before, timeout=4_000)
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("domcontentloaded", timeout=8_000)
                await page.wait_for_timeout(500)
                return True
        except Exception:  # a frame that went away while we looked
            continue
    return False


def _with_consent(action: Any | None) -> Any:
    """page_action: accept a consent dialog first, then the request's own action (typing, a form)."""

    async def act(page: Any) -> None:
        await _accept_consent(page)
        if action is not None:
            await action(page)

    return act


def _type_search(query: str) -> Any:
    """page_action: type the query into the page's search box as a person would and press Enter, then wait
    for the results (a new page, or the same app showing them under a new address). A page without a box
    gets its search button opened first, then its dropdowns chosen by the words."""

    async def act(page: Any) -> None:
        found = await page.evaluate(_FIND_BOX_JS, False)
        if not found and await page.evaluate(_OPEN_BOX_JS):
            await page.wait_for_timeout(600)
            found = await page.evaluate(_FIND_BOX_JS, True)
        if not found:
            await _pick_options(page, query)
            return
        box = page.locator("[data-carstat-box]").first
        before = page.url
        with contextlib.suppress(Exception):
            await box.scroll_into_view_if_needed(timeout=3_000)
        try:
            await box.click(timeout=5_000)
        except Exception:  # covered by a banner or a sticky header: focus it the way a script would
            await box.focus()
        await box.fill("")
        await box.type(query, delay=60)  # keystrokes: script-built boxes listen to them, not to value
        await page.wait_for_timeout(400)
        await box.press("Enter")
        await _settle(page, before)

    return act


# JSON answers of the page's own data calls, collected per fetch (the browser adapters set and read it)
_JSON_SINK: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar("json_sink", default=None)
MAX_JSON_CALLS = 40
MAX_JSON_BYTES = 3_000_000


def _record_json(sink: list[dict[str, Any]]) -> Any:
    """page_setup: keep the JSON the page fetches for itself (XHR/fetch), with the request that asked for it."""

    async def on_response(resp: Any) -> None:
        try:
            req = resp.request
            if req.resource_type not in ("xhr", "fetch") or len(sink) >= MAX_JSON_CALLS:
                return
            if "json" not in (resp.headers.get("content-type") or "").lower():
                return
            body = await resp.body()
            if len(body) > MAX_JSON_BYTES:
                return
            sink.append(
                {
                    "url": resp.url,
                    "method": req.method,
                    "post": req.post_data if req.method != "GET" else None,
                    "status": resp.status,
                    "data": json.loads(body),
                }
            )
        except Exception:  # a closed page, a bad body: not the page's answer we're after
            return

    async def setup(page: Any) -> None:  # Scrapling's async sessions await page_setup
        page.on("response", on_response)

    return setup


def _prefer_data_calls(res: AdapterResult, calls: list[dict[str, Any]], url: str) -> AdapterResult:
    """Entries the page loaded through its own data calls, when they hold far more than its HTML shows
    (results rendered by script, a "load more" list). The call that answered is kept in meta["data_call"]
    (url, method, body): the site's own search API, for the site profile."""
    if res.outcome != Outcome.OK or not calls or isinstance((res.data or {}).get("extract"), dict):
        return res  # v2 already weighed the data calls with every other source
    from carstat.extract.embedded import json_items

    data = res.data if isinstance(res.data, dict) else {}
    listed = data.get("items")
    shown: list[Any] = listed if isinstance(listed, list) else []
    lists: list[dict[str, Any]] = []
    for call in calls:
        if not 200 <= int(call.get("status") or 0) < 300:
            continue
        items = json_items(call.get("data"), str(res.final_url or url))
        if items:
            lists.append({"items": items, "call": {k: call.get(k) for k in ("url", "method", "post")}})
    if not lists:
        return res
    # every list stays for the caller to compare by content (a calendar or menu call can be the biggest)
    meta = {**res.meta, "data_lists": lists}
    best = max(lists, key=lambda x: len(x["items"]))
    if len(best["items"]) < 2 * max(len(shown), 2):
        return res.model_copy(update={"meta": meta})
    meta["data_call"] = best["call"]
    return res.model_copy(update={"data": {**data, "items": best["items"]}, "meta": meta})


_SESSION_LEVEL = {"headless", "hide_canvas", "block_webrtc", "proxy"}


class BrowserAdapter(_ScraplingBase):
    route = Route.BROWSER
    rendered = True

    def __init__(self, settings: Settings, sessions: BrowserSessions | None = None) -> None:
        super().__init__(settings)
        self.sessions = sessions  # warm per-site browsers; None = one-shot browser per page

    async def run(self, req: FetchRequest, profile: SiteProfile | None) -> AdapterResult:
        if not req.capture_json:
            return await super().run(req, profile)
        sink: list[dict[str, Any]] = []
        token = _JSON_SINK.set(sink)
        try:
            res = await super().run(req, profile)
        finally:
            _JSON_SINK.reset(token)
        return _prefer_data_calls(res, sink, req.url or "")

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
        elif req.type_query:
            kw["page_action"] = _type_search(req.type_query)
        kw["page_action"] = _with_consent(kw.get("page_action"))
        sink = _JSON_SINK.get()
        if sink is not None:
            kw["page_setup"] = _record_json(sink)
        if self.sessions is None:
            from scrapling.fetchers import StealthyFetcher

            return await StealthyFetcher.async_fetch(url, **kw)
        site = req.domain or "_"
        kw = {k: v for k, v in kw.items() if k not in _SESSION_LEVEL}
        page = await self.sessions.fetch(site, url, **kw)
        if req.form is not None or req.type_query:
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
