import httpx

from carstat.workers import webhooks


def patch(monkeypatch, codes):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(codes.pop(0) if codes else 200)

    real = httpx.AsyncClient

    def client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(webhooks.httpx, "AsyncClient", client)

    async def nosleep(_):
        return None

    monkeypatch.setattr(webhooks.asyncio, "sleep", nosleep)
    return calls


async def test_webhook_retries_5xx_then_succeeds(monkeypatch):
    calls = patch(monkeypatch, [503, 200])
    r = await webhooks.send("https://hooks.example/x", {"job_id": "1"})
    assert r == {"ok": True, "status": 200, "attempts": 2} and len(calls) == 2
    assert calls[0].headers["content-type"] == "application/json"


async def test_webhook_gives_up_on_4xx(monkeypatch):
    calls = patch(monkeypatch, [404, 200])
    r = await webhooks.send("https://hooks.example/x", {})
    assert not r["ok"] and r["error"] == "http 404" and len(calls) == 1
