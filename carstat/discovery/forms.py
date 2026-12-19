"""A site's own search form, read and filled the way a person would, for any site.

Read: every <form> on a page (GET or POST, its accept-charset or the page's charset), with its text boxes,
lists (<select>), hidden values and labels. Forms guarded by an empty captcha/token field are skipped.

Fill (from discovery.query.Filters):
  - words -> list options whose text is those words ('Acme', 'Alfa Blue'; counts like '(717)' ignored),
    longest run first, each list used once; words still left go to the form's text box if it has one
  - year range -> the two lists of years (or year-named boxes): min to the one marked from/min/ot/von...,
    max to the one marked to/max/do/bis..., else first = min, second = max; nearest option when exact is missing
  - price range -> boxes/lists named for price (price, preis, prix, precio, cena, ...), same min/max rule
A form is worth using when it places at least one word (or has a text box for them).
Browser routes submit the real form on the page (dependent lists filled by the page after a change get the
leftover words); HTTP posts/gets the same fields encoded in the form's charset.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.core.models import FormPost
from carstat.discovery.query import Filters
from carstat.discovery.utility import is_utility
from carstat.extract.items import decode_html

_GUARD = re.compile(r"token|captcha|recaptcha|turnstile|hcaptcha", re.I)
_CHARSET = re.compile(r"""<meta[^>]+charset=["']?([\w-]+)""", re.I)
_COUNT = re.compile(r"\(\s*[\d\s.,]+\)\s*$")
_YEAR_OPT = re.compile(r"^(19\d{2}|20\d{2})$")
_MIN = re.compile(r"(?<![a-z])(?:min|from|von|desde|od|ot|\u043e\u0442|start|low)(?![a-z])|min$|from$", re.I)
_MAX = re.compile(r"(?<![a-z])(?:max|to|bis|hasta|do|\u0434\u043e|end|high)(?![a-z])|max$|to$", re.I)
_YEAR_HINT = re.compile(r"year|jahr|ann[eé]e|anno|a[ñn]o|rok|jaar|godin|год|yr|erstzulassung|registration", re.I)
_PRICE_HINT = re.compile(r"price|preis|prix|precio|prezzo|cena|цена|cijena|pris|prijs|budget|cost|eur|usd", re.I)
_SEARCH_WORDS = re.compile(
    r"search|suche|recherche|busca|buscar|ricerca|cerca|szukaj|zoek|s[oö]k|haku|hledat|търс|поиск|arama|find", re.I
)


# forms that do something other than search: never filled, never submitted
_NOT_SEARCH = re.compile(
    r"subscri|abonam|newsletter|log-?in|sign-?in|sign-?up|regist|passw|e-?mail|phone|comment|message|feedback|"
    r"contact|report|abuse|compare|print|checkout|cart|basket|order|payment|(?:^|[_-])(?:name|title|subject)$",
    re.I,
)


def _norm(s: str | None) -> str:
    return " ".join(_COUNT.sub("", (s or "")).lower().split())


@dataclass
class Field:
    name: str
    kind: str  # text | select | hidden | number | other
    value: str = ""
    options: list[tuple[str, str]] = field(default_factory=list)  # (value, text)
    hint: str = ""

    @property
    def years(self) -> list[int]:
        return [int(t) for _v, t in self.options if _YEAR_OPT.match(t.strip())]


@dataclass
class Form:
    page: str
    index: int
    action: str
    method: str
    encoding: str
    fields: list[Field]

    @property
    def text_box(self) -> Field | None:
        boxes = [f for f in self.fields if f.kind == "text" and not _YEAR_HINT.search(f.hint)]
        boxes = [f for f in boxes if not _PRICE_HINT.search(f.hint)]
        return next((f for f in boxes if re.search(r"search|query|^q$|keyword|text|term", f.hint, re.I)), None) or (
            boxes[0] if len(boxes) == 1 else None
        )


@dataclass
class Filled:
    form: Form
    params: list[tuple[str, str]]
    placed: list[str]  # words placed in lists or the text box
    listed: list[str]  # of those, the words placed in lists
    left: list[str]  # words the form could not take (filtered on the results)
    ranges: list[str]  # which ranges the form took

    @property
    def score(self) -> int:
        return 3 * len(self.placed) + 2 * len(self.ranges) - len(self.left)

    def request(self) -> tuple[str, FormPost]:
        """(url, FormPost): url is the full GET URL, or the action for a POST."""
        post = FormPost(
            page=self.form.page,
            index=self.form.index,
            method=self.form.method,
            fields=self.params,
            encoding=self.form.encoding,
            words=self.left,
        )
        if self.form.method == "post":
            return self.form.action, post
        query = urlencode(self.params, encoding=self.form.encoding, errors="replace")
        return f"{self.form.action}{'&' if '?' in self.form.action else '?'}{query}", post


def _labels(doc: Any) -> dict[str, str]:
    return {lab.get("for"): lab.text_content() for lab in doc.iter("label") if lab.get("for")}


def read_forms(page: str | bytes, page_url: str) -> list[Form]:
    text = decode_html(page)
    try:
        doc = lxml_html.fromstring(text)
    except (ValueError, etree.ParserError):
        return []
    m = _CHARSET.search(text[:4096])
    page_enc = m.group(1) if m else "utf-8"
    labels = _labels(doc)
    out: list[Form] = []
    for idx, form in enumerate(doc.iter("form")):
        fields: list[Field] = []
        guarded = False
        for el in form.iter("input", "select", "textarea"):
            name = el.get("name")
            if not name:
                continue
            hint = " ".join(
                filter(
                    None,
                    [name, el.get("id"), el.get("placeholder"), el.get("aria-label"), el.get("title"),
                     labels.get(el.get("id") or "", "")],
                )
            )  # fmt: skip
            if el.tag == "select":
                opts = [(o.get("value", o.text_content()).strip(), _norm(o.text_content())) for o in el.iter("option")]
                if opts and not _YEAR_OPT.match(opts[0][1]):
                    hint += " " + opts[0][1]  # the empty first option often says what the list is ("from", "make")
                sel = next((o for o in el.iter("option") if o.get("selected") is not None), None)
                value = (sel.get("value", sel.text_content()) if sel is not None else "") or ""
                fields.append(Field(name, "select", value.strip(), opts, hint))
                continue
            typ = (el.get("type") or "text").lower() if el.tag == "input" else "text"
            if typ in ("password", "email"):
                fields.append(Field(name, "password", "", hint=hint))
            elif typ == "hidden":
                if not el.get("value") and _GUARD.search(name):
                    guarded = True
                fields.append(Field(name, "hidden", el.get("value") or "", hint=hint))
            elif typ in ("text", "search", "number", "tel"):
                fields.append(Field(name, "number" if typ == "number" else "text", el.get("value") or "", hint=hint))
            elif typ in ("checkbox", "radio") and el.get("checked") is not None:
                fields.append(Field(name, "other", el.get("value") or "on", hint=hint))
        visible = [x for x in fields if x.kind != "hidden"]
        if guarded or not visible or any(x.kind == "password" for x in fields):
            continue
        if _NOT_SEARCH.search(form.get("action") or "") or any(_NOT_SEARCH.search(x.name) for x in visible):
            continue  # a sign-in, subscribe, "save this search", contact or compare form
        action = urljoin(page_url, form.get("action") or page_url).split("#")[0]
        if urlsplit(action).hostname != urlsplit(page_url).hostname:
            continue
        enc = (form.get("accept-charset") or page_enc).split()[0].split(",")[0]
        out.append(Form(page_url, idx, action, (form.get("method") or "get").lower(), enc, fields))
    return out


def search_page_links(page: str | bytes, base_url: str, limit: int = 2) -> list[str]:
    """Links to the site's own search page (advanced search), by their path or text, same host."""
    try:
        doc = lxml_html.fromstring(decode_html(page))
    except (ValueError, etree.ParserError):
        return []
    host = urlsplit(base_url).hostname
    out: list[str] = []
    for a in doc.iter("a"):
        url = urljoin(base_url, (a.get("href") or "").strip()).split("#")[0]
        u = urlsplit(url)
        if u.hostname != host or url in out or url.rstrip("/") == base_url.rstrip("/"):
            continue
        if is_utility([p for p in u.path.split("/") if p]):  # a saved-searches or account page holds no search form
            continue
        if _SEARCH_WORDS.search(u.path) or _SEARCH_WORDS.search(a.text_content() or ""):
            out.append(url)
        if len(out) >= limit:
            break
    return out


def _place_words(fields: list[Field], words: list[str]) -> tuple[dict[str, str], list[str], list[str]]:
    chosen: dict[str, str] = {}
    left = list(words)
    placed: list[str] = []
    lists = [f for f in fields if f.kind == "select" and len(f.years) < 5]
    for n in range(min(3, len(left)), 0, -1):
        i = 0
        while i + n <= len(left):
            want = " ".join(left[i : i + n])
            hit = None
            for f in lists:
                if f.name in chosen:
                    continue
                for value, text in f.options:
                    if text == want and value:
                        hit = (f, value)
                        break
                if hit:
                    break
            if hit:
                chosen[hit[0].name] = hit[1]
                placed += left[i : i + n]
                del left[i : i + n]
            else:
                i += 1
    return chosen, placed, left


def _pick(f: Field, want: int | float, low: bool) -> str | None:
    """A list's option for a bound: exact, else the nearest that keeps the range wide enough."""
    nums: list[tuple[float, str]] = []
    for value, text in f.options:
        m = re.search(r"\d[\d\s.,]*", text)
        if m:
            try:
                nums.append((float(re.sub(r"[\s.,]", "", m.group(0))), value))
            except ValueError:
                continue
    if not nums:
        return None
    exact = [v for n, v in nums if n == want]
    if exact:
        return exact[0]
    if low:
        below = [(n, v) for n, v in nums if n <= want]
        return max(below)[1] if below else None
    above = [(n, v) for n, v in nums if n >= want]
    return min(above)[1] if above else None


def _bounds(cands: list[Field]) -> tuple[Field | None, Field | None]:
    lo = next((f for f in cands if _MIN.search(f.hint) and not _MAX.search(f.hint)), None)
    hi = next((f for f in cands if f is not lo and _MAX.search(f.hint)), None)
    rest = [f for f in cands if f is not lo and f is not hi]
    if lo is None and rest:
        lo = rest.pop(0)
    if hi is None and rest:
        hi = rest.pop(0)
    return lo, hi


def fill(form: Form, f: Filters) -> Filled | None:
    chosen, placed, left = _place_words(form.fields, f.words)
    ranges: list[str] = []
    year_fields = [
        x for x in form.fields if len(x.years) >= 5 or (x.kind in ("text", "number") and _YEAR_HINT.search(x.hint))
    ]
    price_fields = [
        x
        for x in form.fields
        if x not in year_fields and x.kind in ("text", "number", "select") and _PRICE_HINT.search(x.hint)
    ]
    for cands, lo_v, hi_v, label in (
        (year_fields, f.year_min, f.year_max, "year"),
        (price_fields, f.price_min, f.price_max, "price"),
    ):
        if (lo_v is None and hi_v is None) or not cands:
            continue
        lo, hi = _bounds(cands)
        for fld, v, low in ((lo, lo_v, True), (hi, hi_v, False)):
            if fld is None or v is None:
                continue
            val = _pick(fld, v, low) if fld.kind == "select" else str(int(v) if v == int(v) else v)
            if val is not None:
                chosen[fld.name] = val
                ranges.append(label)
    box = form.text_box
    chosen_box: str | None = None
    if box is not None and left:
        chosen[box.name] = chosen_box = " ".join(left)
        placed, left = placed + left, []
    if not placed:
        return None
    params: list[tuple[str, str]] = []
    for fld in form.fields:
        if fld.name in chosen:
            params.append((fld.name, chosen.pop(fld.name)))
        elif fld.kind in ("hidden", "other") or (fld.kind == "select" and fld.value):
            params.append((fld.name, fld.value))
    listed = [w for w in placed if box is None or w not in (chosen_box or "").split()]
    return Filled(form, params, placed, listed, left, sorted(set(ranges)))


def best_fill(forms: list[Form], f: Filters) -> Filled | None:
    filled = [x for x in (fill(form, f) for form in forms) if x is not None]
    return max(filled, key=lambda x: x.score) if filled else None
