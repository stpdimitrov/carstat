"""Prometheus metrics at GET /metrics, computed from Postgres + Redis at scrape time.

The API and every worker are separate processes; reading the shared state keeps the numbers correct
however many processes run, with nothing to aggregate. Windowed metrics cover the last 24 hours.
"""

from __future__ import annotations

from typing import Any

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.workers.tasks import QUEUES

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_JOBS = "SELECT status, coalesce(queue, '') AS queue, count(*) FROM jobs GROUP BY 1, 2"
_ATTEMPTS = """
SELECT a->>'route' AS route, a->>'outcome' AS outcome, count(*) AS n, coalesce(avg((a->>'ms')::float), 0) AS ms
FROM jobs, jsonb_array_elements(jobs.attempts) a
WHERE jobs.created_at > now() - interval '24 hours'
GROUP BY 1, 2
"""
_SITES = """
SELECT domain, count(*) FILTER (WHERE status = 'done') AS ok, count(*) AS n
FROM jobs
WHERE created_at > now() - interval '24 hours' AND domain IS NOT NULL
  AND status IN ('done', 'no_data', 'needs_human', 'needs_review', 'error')
GROUP BY 1 ORDER BY n DESC LIMIT 100
"""
_LATENCY = """
SELECT coalesce(route, 'none') AS route,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - started_at)) AS p50,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - started_at)) AS p95,
  count(*) AS n
FROM jobs
WHERE finished_at > now() - interval '24 hours' AND started_at IS NOT NULL AND parent_id IS NULL
GROUP BY 1
"""
_RECORDS = "SELECT schema_name, valid, count(*) FROM records GROUP BY 1, 2"
_SCHEDULES = "SELECT enabled, count(*) FROM schedules GROUP BY 1"


class _Static(Collector):
    def __init__(self, families: list[Any]) -> None:
        self.families = families

    def collect(self) -> Any:
        yield from self.families


async def render(sessions: async_sessionmaker[AsyncSession], redis: Any) -> bytes:
    fams: list[Any] = []
    async with sessions() as s:
        jobs = CounterMetricFamily("carstat_jobs", "Jobs by current status and pool", labels=["status", "queue"])
        for status, queue, n in (await s.execute(text(_JOBS))).all():
            jobs.add_metric([status, queue], n)
        fams.append(jobs)

        att = GaugeMetricFamily(
            "carstat_route_attempts_24h", "Router attempts by rung and outcome (24h)", labels=["route", "outcome"]
        )
        att_ms = GaugeMetricFamily(
            "carstat_route_attempt_ms_avg_24h",
            "Mean attempt time per rung and outcome (24h)",
            labels=["route", "outcome"],
        )
        for route, outcome, n, ms in (await s.execute(text(_ATTEMPTS))).all():
            att.add_metric([route, outcome], n)
            att_ms.add_metric([route, outcome], float(ms))
        fams += [att, att_ms]

        rate = GaugeMetricFamily(
            "carstat_site_success_ratio_24h", "Done / finished jobs per site (24h)", labels=["site"]
        )
        fin = GaugeMetricFamily("carstat_site_jobs_finished_24h", "Finished jobs per site (24h)", labels=["site"])
        for domain, ok, n in (await s.execute(text(_SITES))).all():
            rate.add_metric([domain], ok / n if n else 0.0)
            fin.add_metric([domain], n)
        fams += [rate, fin]

        lat = GaugeMetricFamily(
            "carstat_job_seconds_24h", "Job latency start->finish by winning route (24h)", labels=["route", "quantile"]
        )
        for route, p50, p95, _n in (await s.execute(text(_LATENCY))).all():
            lat.add_metric([route, "0.5"], float(p50 or 0))
            lat.add_metric([route, "0.95"], float(p95 or 0))
        fams.append(lat)

        rec = GaugeMetricFamily("carstat_records", "Stored records by schema and validity", labels=["schema", "valid"])
        for schema, valid, n in (await s.execute(text(_RECORDS))).all():
            rec.add_metric([schema, str(valid).lower()], n)
        fams.append(rec)

        sch = GaugeMetricFamily("carstat_schedules", "Schedules by enabled flag", labels=["enabled"])
        for enabled, n in (await s.execute(text(_SCHEDULES))).all():
            sch.add_metric([str(enabled).lower()], n)
        fams.append(sch)

    depth = GaugeMetricFamily("carstat_queue_depth", "Jobs waiting in each arq queue", labels=["queue"])
    for pool, name in QUEUES.items():
        depth.add_metric([pool], int(await redis.zcard(name)))
    fams.append(depth)

    reg = CollectorRegistry(auto_describe=False)
    reg.register(_Static(fams))
    return generate_latest(reg)
