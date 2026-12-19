"""The entries in an API answer (api-anything): a table, a list, or the list a JSON object wraps them in."""

from __future__ import annotations

from typing import Any


def _dicts(v: Any) -> bool:
    return isinstance(v, list) and any(isinstance(x, dict) for x in v)


def api_rows(data: Any) -> list[dict[str, Any]] | None:
    """Rows of an API answer, or None when it is a single object (not a list of entries).

    {"columns": [...], "rows": [[...]]} -> one dict per row
    [{...}, ...]                       -> the list
    {"results": [{...}], "total": 9}   -> the longest list of objects, at the top or one level down
    {"results": [], "total": 0}        -> [] (a list container with nothing in it)
    """
    if isinstance(data, dict) and isinstance(data.get("rows"), list) and isinstance(data.get("columns"), list):
        cols = data["columns"]
        return [dict(zip(cols, r, strict=False)) for r in data["rows"] if isinstance(r, list)]
    if isinstance(data, list):
        return [r if isinstance(r, dict) else {"value": r} for r in data]
    if not isinstance(data, dict):
        return None
    levels = [data, *(v for v in data.values() if isinstance(v, dict))]
    lists = [v for obj in levels for v in obj.values() if _dicts(v)]
    if lists:
        return [r for r in max(lists, key=len) if isinstance(r, dict)]
    empty = [v for obj in levels for v in obj.values() if isinstance(v, list) and not v]
    return [] if empty else None


def describe(data: Any) -> str:
    """A short shape of an answer, for a person reading why it gave no entries."""
    if isinstance(data, dict):
        keys = ", ".join(list(map(str, data))[:8])
        return f"an object with keys {keys}" if keys else "an empty object"
    if isinstance(data, list):
        return f"a list of {len(data)}"
    return type(data).__name__ if data is not None else "nothing"
