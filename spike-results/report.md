# Phase 1 spike: live run (2026-12-16, macOS, Scrapling 0.5.4, api-anything client 0.4.0, Node 25.3)

| case | run | status | route | secs | got | ladder |
|---|---|---|---|---|---|---|
| static (books.toscrape.com) | 1 | done | **http** | 10.0* | title=20, price=20 | catalog:skipped (site known, no URL op) → learn:skipped (no spec) → http:ok |
| static (books.toscrape.com) | 2 | done | **http** | 0.6 | title=20, price=20 | http:ok |
| JS-rendered (quotes.toscrape.com/js) | 1 | done | **browser** | 5.4 | quote=10, author=10 | catalog:skipped → learn:skipped → http:needs_js (96 chars of text) → browser:ok |
| JS-rendered (quotes.toscrape.com/js) | 2 | done | **browser** | 3.0 | quote=10, author=10 | browser:ok |
| free-text "BMW 550 lots" | 1 | done | **catalog** | 1.7 | 3 IAAI lots | catalog:ok (iaai.searchVehicles q="BMW 550", tier 1 plain HTTP) |
| free-text "BMW 550 lots" | 2 | done | **catalog** | 0.6 | 3 IAAI lots | catalog:ok |
| Cloudflare (nopecha demo) | 1 | done | **stealth** | 71.6 | landing page /demo (title, 50 links) | catalog:skipped → learn:skipped → http:blocked (cloudflare interstitial, 403) → stealth:ok |
| Cloudflare (nopecha demo) | 2 | done | **stealth** | 66.0 | same | stealth:ok (remembered) |

\* 8.4 s of this is the one-time cold start of `api-anything serve`.

Sample (BMW): "2027 BMW 550 XE", stock 46310210, front-end collision, 3,528 mi, VIN masked by IAA
(WBA13FK05VC******), San Diego CA, ACV $86,067.

Cloudflare runs at 5a80b60. Of the ~66 s, about 60 s is Scrapling's network-idle wait before the Turnstile is detected; the solve itself takes ~4 s. This is a Phase 2 item.
