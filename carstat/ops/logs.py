"""Structured logs: one JSON object per line on stderr.

Extra fields: `log.info("done", extra={"job_id": ..., "domain": ...})`. Inside a worker task the current
job id and pool are added automatically (contextvars), so every line a job causes can be grepped by job.
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

job_ctx: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("carstat_job", default=None)

_STD = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "lvl": record.levelname,
            "log": record.name,
            "msg": record.getMessage(),
        }
        if ctx := job_ctx.get():
            out.update(ctx)
        for k, v in record.__dict__.items():
            if k not in _STD and not k.startswith("_"):
                out[k] = v
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def setup_logging(level: str | int = "INFO", *, json_logs: bool = True) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if json_logs else logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Scrapling configures its own "scrapling" logger at import (INFO, own handler): route it through ours.
    import scrapling.core.utils  # noqa: F401  # make sure its setup ran before we override it

    sl = logging.getLogger("scrapling")
    sl.handlers[:] = []
    sl.propagate = True
    sl.setLevel(logging.INFO if logging.getLevelName(level) == "DEBUG" else logging.WARNING)
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
