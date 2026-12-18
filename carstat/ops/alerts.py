"""Alerts for a human: a job ended in needs_human, or a site failed N jobs in a row.

Channels: a webhook (JSON with a Slack-compatible `text`) and/or email over SMTP. One alert per
site + kind per cooldown (Redis SET NX), shared by all workers. Sending never raises.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Any

import httpx

from carstat.config import Settings
from carstat.core.router.profiles import SiteProfile

log = logging.getLogger("carstat.alerts")


class Alerter:
    def __init__(self, settings: Settings, redis: Any) -> None:
        self.s, self.redis = settings, redis

    @property
    def enabled(self) -> bool:
        return bool(self.s.alert_webhook_url or (self.s.alert_email_to and self.s.smtp_host))

    async def check_job(self, job: dict[str, Any], profile: SiteProfile | None) -> list[str]:
        """Called once per finished job. Returns the alert kinds sent."""
        if not self.enabled or job.get("status") in (None, "done", "no_data", "not_found", "rejected"):
            return []
        site = job.get("domain") or job.get("site") or "unknown"
        sent = []
        if job["status"] == "needs_review":
            reasons = ((job.get("stats") or {}).get("review") or {}).get("reasons") or []
            if await self.send(
                "needs_review",
                site,
                f"Carstat: {site} needs your review",
                f"Job {job['id']} was held, nothing was stored:\n- "
                + "\n- ".join(reasons or ["no reason recorded"])
                + f"\nApprove: POST /v1/jobs/{job['id']}/approve  Reject: POST /v1/jobs/{job['id']}/reject",
                job,
            ):
                sent.append("needs_review")
            return sent
        if job["status"] == "needs_human":
            reason = _last_detail(job.get("attempts") or [])
            if await self.send(
                "needs_human",
                site,
                f"Carstat: {site} needs a human",
                f"Job {job['id']} tried every allowed route and was blocked or empty.\nLast attempt: {reason}",
                job,
            ):
                sent.append("needs_human")
        streak = profile.failure_count if profile else 0
        if streak >= self.s.alert_failure_streak and await self.send(
            "failure_streak",
            site,
            f"Carstat: {site} failed {streak} jobs in a row",
            f"Last job {job['id']} ended as {job['status']}. Check GET /v1/sites/{site} or override its route.",
            job,
        ):
            sent.append("failure_streak")
        return sent

    async def send(self, kind: str, site: str, title: str, body: str, job: dict[str, Any] | None = None) -> bool:
        key = f"carstat:alert:{kind}:{site}"
        if not await self.redis.set(key, "1", nx=True, ex=self.s.alert_cooldown_s):
            return False  # cooling down
        payload = {"text": f"*{title}*\n{body}", "kind": kind, "site": site, "title": title, "job": job}
        results = await asyncio.gather(self._webhook(payload), self._email(title, body), return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                log.warning("alert channel failed: %s", r, extra={"kind": kind, "site": site})
        log.info("alert sent", extra={"kind": kind, "site": site})
        return True

    async def _webhook(self, payload: dict[str, Any]) -> None:
        if not self.s.alert_webhook_url:
            return
        async with httpx.AsyncClient(timeout=self.s.webhook_timeout_s) as c:
            r = await c.post(self.s.alert_webhook_url, json=payload)
            r.raise_for_status()

    async def _email(self, subject: str, body: str) -> None:
        if not (self.s.alert_email_to and self.s.smtp_host):
            return
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, self.s.alert_email_from, self.s.alert_email_to
        msg.set_content(body)
        await asyncio.to_thread(self._smtp_send, msg)

    def _smtp_send(self, msg: EmailMessage) -> None:
        assert self.s.smtp_host
        with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=20) as smtp:
            if self.s.smtp_starttls:
                smtp.starttls()
            if self.s.smtp_user and self.s.smtp_password:
                smtp.login(self.s.smtp_user, self.s.smtp_password)
            smtp.send_message(msg)


def _last_detail(attempts: list[dict[str, Any]]) -> str:
    real = [a for a in attempts if a.get("outcome") != "skipped"] or attempts
    if not real:
        return "-"
    a = real[-1]
    return f"{a.get('route')}: {a.get('outcome')} ({a.get('detail') or ''})"
