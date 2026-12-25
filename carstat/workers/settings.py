"""arq WorkerSettings for the two pools. Run: `carstat worker light` / `carstat worker browser`."""

from __future__ import annotations

from typing import Any

from arq import cron, func
from arq.connections import RedisSettings

from carstat.config import Settings, get_settings
from carstat.workers.tasks import QUEUES, run_browser, run_light, scheduler_tick, shutdown, startup


def worker_settings(pool: str, settings: Settings | None = None) -> type:
    s = settings or get_settings()
    light = pool == "light"
    fn = run_light if light else run_browser
    timeout = s.light_job_timeout_s if light else s.browser_task_timeout_s

    attrs: dict[str, Any] = {
        "functions": [func(fn, name=fn.__name__, timeout=timeout, max_tries=50)],  # deferrals count as tries
        "queue_name": QUEUES[pool],
        "max_jobs": s.light_max_jobs if light else s.browser_max_jobs,
        "redis_settings": RedisSettings.from_dsn(s.redis_url),
        "on_startup": startup,
        "on_shutdown": shutdown,
        "keep_result": 3600,
        "health_check_key": f"carstat:health:{pool}",
    }
    if light and s.scheduler_enabled:  # one tick per minute across all light workers (unique cron job)
        attrs["cron_jobs"] = [cron(scheduler_tick, second=0, unique=True, run_at_startup=True, timeout=60)]
    return type(f"{pool.title()}WorkerSettings", (), attrs)
