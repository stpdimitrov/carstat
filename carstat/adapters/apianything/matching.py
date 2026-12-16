"""Pick an api-anything operation (and its args) for a request from find_sites results. Pure logic."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_WORD = re.compile(r"[\w.+-]+", re.U)
QUERY_PARAM_NAMES = {"q", "query", "keyword", "keywords", "term", "search", "text", "s", "searchterm"}


@dataclass
class Candidate:
    site: str
    op: str
    domain: str
    args: dict[str, Any]
    score: float
    why: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _domain_ok(match_domain: str, wanted: str | None, aliases: list[str] | None = None, site: str = "") -> bool:
    if not wanted:
        return True
    wanted = wanted.lower().removeprefix("www.")
    if site and wanted == site.lower():
        return True
    for d in [match_domain, *(aliases or [])]:
        d = (d or "").lower()
        if d and (wanted == d or wanted.endswith("." + d) or d.endswith("." + wanted)):
            return True
    return False


def residual_query(query: str, matched_words: list[str]) -> str:
    """'sqlite stories' with matched ['stories'] -> 'sqlite'. Capability words out, values in."""
    drop = {w.lower() for w in matched_words}
    kept = [w for w in _WORD.findall(query) if w.lower() not in drop]
    return " ".join(kept) or query


def candidates(found: dict[str, Any], *, query: str | None, domain: str | None, url: str | None) -> list[Candidate]:
    out: list[Candidate] = []
    for rank, m in enumerate(found.get("matches") or []):
        mdomain = str(m.get("domain") or "")
        if not _domain_ok(mdomain, domain, m.get("aliases"), str(m.get("site") or "")):
            continue
        for op in m.get("operations") or []:
            params = op.get("params") or []
            required = [p for p in params if p.get("required")]
            if op.get("write"):
                continue
            # 1) URL request: only an op that takes the URL itself can be called blindly.
            if url:
                if len(required) == 1 and required[0].get("name", "").lower() in {"url", "link", "href"}:
                    out.append(
                        Candidate(m["site"], op["name"], mdomain, {required[0]["name"]: url}, 100 - rank, "url op")
                    )
                continue
            # 2) Query request: one required string param we can fill with the residual query.
            if not query or len(required) != 1:
                continue
            p = required[0]
            if p.get("type", "string") != "string":
                continue
            op_matched = op.get("matched") or []
            if not op_matched and not domain:
                continue  # lexical match only on the site, not this capability
            pname = str(p.get("name", "")).lower()
            score = 10.0 * len(op_matched) + (5 if pname in QUERY_PARAM_NAMES else 0) - rank
            value = residual_query(query, [*op_matched, *(m.get("matched") or [])])
            out.append(Candidate(m["site"], op["name"], mdomain, {p["name"]: value}, score, f"matched {op_matched}"))
    out.sort(key=lambda c: c.score, reverse=True)
    return out
