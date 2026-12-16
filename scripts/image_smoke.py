"""Run inside the image: the browser route renders a local page (Chromium + system libs are present)."""

import asyncio
import http.server
import threading

from carstat.adapters.scrapling.sessions import BrowserSessions
from carstat.config import Settings


class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"<html><body><h1 id=x>image ok</h1><script>document.title='rendered'</script></body></html>"
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a: object) -> None:
        pass


async def main() -> None:
    srv = http.server.HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pool = BrowserSessions(Settings())
    try:
        page = await pool.fetch(
            "local", f"http://127.0.0.1:{srv.server_port}/", network_idle=True, solve_cloudflare=True
        )
        assert page.status == 200 and b"image ok" in page.body, page.status
        print("browser ok:", page.status)
    finally:
        await pool.aclose()
        srv.shutdown()


asyncio.run(main())
