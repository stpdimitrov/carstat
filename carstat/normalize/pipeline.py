"""Fetch result -> validated rows of one schema.

Order (per row): per-site mapping -> alias mapping (+ selector fields) -> schema enrich -> optional LLM
extraction (pluggable, off by default) -> validate. Invalid rows are returned with errors, never dropped.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import ValidationError

from carstat.extract.api_rows import api_rows
from carstat.normalize.parse import key_of, parse_price
from carstat.normalize.registry import BaseRecord, all_schemas, get_schema
from carstat.normalize.sites import get_mapping


@dataclass
class NormalizedRow:
    schema: str
    dedupe_key: str
    data: dict[str, Any]
    valid: bool
    errors: list[dict[str, Any]] = field(default_factory=list)
    source: str | None = None
    source_url: str | None = None


class LLMExtractor(Protocol):
    def extract(self, schema: type[BaseRecord], row: dict[str, Any], raw_text: str | None) -> dict[str, Any]: ...


# ---- rows out of adapter data -------------------------------------------------------------------


def _jsonld_items(items: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("@type") == "ItemList":
            for el in it.get("itemListElement") or []:
                if isinstance(el, dict):
                    inner = el.get("item")
                    out.append(inner if isinstance(inner, dict) else el)
            continue
        if it.get("@type") in ("WebSite", "WebPage", "BreadcrumbList", "Organization", "SearchAction"):
            continue
        out.append(it)
    return out


def extract_rows(data: Any) -> tuple[list[dict[str, Any]], str]:
    """Returns (rows, kind). kind: api | fields | jsonld | page."""
    if not isinstance(data, dict) or ("json_ld" not in data and "fields" not in data):  # an api-anything answer
        rows = api_rows(data)  # a table, a list, or the list an object wraps ({"items": [...]}, {"results": [...]})
        if rows is not None:
            return rows, "api"
        if not isinstance(data, dict):
            return ([{"value": data}] if data is not None else []), "api"
        return [data], "api"  # a single object
    fields = data.get("fields") or {}
    if fields and any(fields.values()):
        n = max(len(v) for v in fields.values())
        rows = [{k: (v[i] if i < len(v) else None) for k, v in fields.items()} for i in range(n)]
        return rows, "fields"
    items = _jsonld_items(data.get("json_ld") or [])
    listed = data.get("items") if isinstance(data.get("items"), list) else []
    if len(items) >= 2 or (items and not listed):  # publisher's own structured data wins
        return items, "jsonld"
    if listed:
        return [i for i in listed if isinstance(i, dict)], "list"
    page = {"title": data.get("title"), "url": data.get("canonical"), "description": data.get("description")}
    return ([page] if any(page.values()) else []), "page"


# ---- schema choice ----------------------------------------------------------------------------------


def detect_schema(rows: list[dict[str, Any]], hint: str | None = None) -> str:
    if hint:
        return hint
    types: set[str] = set()
    keys: set[str] = set()
    for r in rows[:20]:
        t = r.get("@type")
        types.update(t if isinstance(t, list) else [t] if isinstance(t, str) else [])
        keys.update(key_of(k) for k in r)
    schemas = all_schemas()
    for sch in schemas:
        if types & set(sch.jsonld_types):
            return sch.name
    # Most distinctive key matches win; the schemas declare their own keys (core knows no domain).
    best, best_n = "generic", 0
    for sch in schemas:
        n = len(keys & set(sch.detect_keys))
        if n > best_n:
            best, best_n = sch.name, n
    if best_n == 0 and rows:
        texts = [" | ".join(str(v) for v in r.values() if isinstance(v, str | int | float)) for r in rows[:20]]
        for sch in schemas:
            rx = sch.detect_text
            if rx is not None and sum(bool(rx.search(t)) for t in texts) * 2 >= len(texts):
                return sch.name
    return best


# ---- one row ------------------------------------------------------------------------------------------


def _map_aliases(schema: type[BaseRecord], row: dict[str, Any]) -> dict[str, Any]:
    index = {alias: canon for canon, als in schema.aliases.items() for alias in als}
    rank = {alias: n for als in schema.aliases.values() for n, alias in enumerate(als)}
    canon_fields = set(schema.model_fields) - {"attributes"}
    out: dict[str, Any] = {}
    attrs: dict[str, Any] = {}

    def order(kv: tuple[str, Any]) -> int:  # the field itself, then aliases by rank: key order never matters
        return -1 if kv[0] in canon_fields else rank.get(key_of(kv[0]), 999)

    for k, v in sorted(row.items(), key=order):
        if k.startswith("@") or v is None or v == "":
            continue
        canon = k if k in canon_fields else index.get(key_of(k))
        if canon and canon not in out:
            out[canon] = v
        else:
            attrs[k] = v
    # price may carry the currency ("$86,067 USD") or be a schema.org Offer
    if "price" in out:
        p = out["price"]
        if isinstance(p, list) and p:
            p = p[0]
        amount, cur = parse_price(p)
        out["price"] = amount
        if cur and not out.get("currency"):
            out["currency"] = cur
    if isinstance(out.get("currency"), str):
        out["currency"] = out["currency"].strip().upper() or None
    for k in ("brand", "make", "manufacturer"):  # schema.org Brand objects
        if isinstance(out.get(k), dict):
            out[k] = out[k].get("name")
    if isinstance(out.get("image"), list):
        out["image"] = out["image"][0] if out["image"] else None
    if isinstance(out.get("image"), dict):
        out["image"] = out["image"].get("url")
    # coerce scalars the schema types as str
    for k, v in list(out.items()):
        if isinstance(v, (dict, list)) and k not in ("attributes",):
            out[k] = json.dumps(v, ensure_ascii=False, default=str)
    if attrs:
        out["attributes"] = attrs
    return out


def _validate(schema: type[BaseRecord], data: dict[str, Any]) -> tuple[BaseRecord | None, list[dict[str, Any]]]:
    try:
        return schema.model_validate(data), []
    except ValidationError as e:
        errs = [{"loc": ".".join(str(x) for x in err["loc"]), "msg": err["msg"]} for err in e.errors()]
        return None, errs


def normalize(
    data: Any,
    *,
    source: str | None,
    source_url: str | None = None,
    schema_hint: str | None = None,
    llm: LLMExtractor | None = None,
    raw_text: str | None = None,
) -> list[NormalizedRow]:
    rows, kind = extract_rows(data)
    if isinstance(data, dict) and data.get("canonical") and kind in ("page", "jsonld"):
        source_url = str(data["canonical"])  # list pages: canonical often points at the site root
    mapping = get_mapping(source)
    if mapping:
        schema_hint = schema_hint or mapping[0]
        rows = [mapping[1](r) for r in rows]
    schema = get_schema(detect_schema(rows, schema_hint))
    out: list[NormalizedRow] = []
    for raw in rows:
        mapped = schema.enrich(_map_aliases(schema, raw))
        if kind in ("page", "jsonld") and not mapped.get("url") and source_url and len(rows) == 1:
            mapped["url"] = source_url
        if llm is not None:
            for k, v in llm.extract(schema, mapped, raw_text).items():
                mapped.setdefault(k, v)
        rec, errors = _validate(schema, mapped)
        if rec is not None:
            out.append(
                NormalizedRow(
                    schema=schema.name,
                    dedupe_key=rec.dedupe_key(source),
                    data={
                        k: v
                        for k, v in rec.model_dump(mode="json", exclude_none=True).items()
                        if not (k == "attributes" and not v)
                    },
                    valid=True,
                    source=source,
                    source_url=rec.url or source_url,
                )
            )
        else:
            # Keep invalid rows: store what we mapped, with errors, keyed so a later valid version replaces it.
            fallback = get_schema("generic").model_construct(
                **{k: v for k, v in mapped.items() if k in ("title", "url", "price", "date")}
            )
            out.append(
                NormalizedRow(
                    schema=schema.name,
                    dedupe_key=fallback.dedupe_key(source),
                    data=json.loads(json.dumps(mapped, default=str)),
                    valid=False,
                    errors=errors,
                    source=source,
                    source_url=mapped.get("url") or source_url,
                )
            )
    return out
