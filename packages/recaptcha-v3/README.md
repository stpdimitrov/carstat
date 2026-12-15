# @carstat/recaptcha-v3

Google reCAPTCHA v3 for carstat: get a token in the browser, verify it on the server.

## Keys

Create a **v3** key at https://www.google.com/recaptcha/admin. Add your domains, plus `localhost` for local work.

- `RECAPTCHA_SITE_KEY`: public, used in the browser.
- `RECAPTCHA_SECRET_KEY`: server only. Never ship it to the client or commit it.

## Browser

```ts
import { getRecaptchaToken } from "@carstat/recaptcha-v3/client";

const token = await getRecaptchaToken(SITE_KEY, "login"); // right before submit
await fetch("/api/login", { method: "POST", body: JSON.stringify({ ...form, recaptchaToken: token }) });
```

## Server

```ts
import { verifyRecaptcha } from "@carstat/recaptcha-v3/server";

const check = await verifyRecaptcha(req.body.recaptchaToken, {
  secret: process.env.RECAPTCHA_SECRET_KEY!,
  action: "login",                 // same action as the client
  hostnames: ["carstat.app"],      // optional
  minScore: 0.5,                   // optional, default 0.5
  remoteIp: req.ip,                // optional
});
if (!check.ok) return res.status(403).json({ error: "recaptcha", reason: check.reason });
```

It fails closed: a missing token, a network error, a wrong action or hostname, or a low score all return `ok: false`.

## Develop

```bash
npm install && npm test
```
