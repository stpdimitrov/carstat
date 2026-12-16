"""HttpAdapter against a local HTTP server serving fixtures (no internet)."""

import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from carstat.adapters.scrapling import HttpAdapter
from carstat.config import Settings
from carstat.core.models import FetchRequest, Outcome

FIX = Path(__file__).parent / "fixtures"


class _Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/forbidden"):
            body = (FIX / "cloudflare_challenge.html").read_bytes()
            self.send_response(403)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Handler, directory=str(FIX)))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    return HttpAdapter(Settings(home=tmp_path))


async def test_http_static_ok(server, adapter):
    res = await adapter.run(FetchRequest(url=f"{server}/static_product.html", selectors={"p": ".price::text"}), None)
    assert res.outcome == Outcome.OK, res.detail
    assert res.data["fields"]["p"] == ["€19.99"]
    assert res.raw and b"Blue Widget" in res.raw


async def test_http_spa_needs_js(server, adapter):
    res = await adapter.run(FetchRequest(url=f"{server}/spa_shell.html"), None)
    assert res.outcome == Outcome.NEEDS_JS


async def test_http_403_challenge_blocked(server, adapter):
    res = await adapter.run(FetchRequest(url=f"{server}/forbidden"), None)
    assert res.outcome == Outcome.BLOCKED and res.status_code == 403


def test_stealth_kwargs_cap_solver_waits(tmp_path):
    from carstat.adapters.scrapling import StealthAdapter

    kw = StealthAdapter(Settings(home=tmp_path))._browser_kwargs(FetchRequest(url="https://x.com"))
    assert kw["solve_cloudflare"] is True
    assert kw["network_idle"] is True  # the solver clicks too early without the pre-solve idle wait
    assert kw["timeout"] <= 30_000  # caps each idle stall inside the solver
