// Server side: verify a token with Google and judge the result.

export interface VerifyOptions {
  secret: string;
  /** Must match the action the client used. */
  action: string;
  /** 0.0 (bot) to 1.0 (human). Default 0.5. */
  minScore?: number;
  /** Hostnames the token may come from; unchecked when omitted. */
  hostnames?: string[];
  remoteIp?: string;
}

export interface VerifyResult {
  ok: boolean;
  reason?: "missing-token" | "request-failed" | "rejected" | "action-mismatch" | "hostname-mismatch" | "low-score";
  score?: number;
  errorCodes?: string[];
}

/** Never throws for a bad token or network error: check `ok`. Fails closed. */
export async function verifyRecaptcha(token: string | null | undefined, opts: VerifyOptions): Promise<VerifyResult> {
  if (!opts.secret) throw new Error("reCAPTCHA secret key is missing");
  if (!token) return { ok: false, reason: "missing-token" };

  const body = new URLSearchParams({ secret: opts.secret, response: token });
  if (opts.remoteIp) body.set("remoteip", opts.remoteIp);

  let data: { success: boolean; score?: number; action?: string; hostname?: string; "error-codes"?: string[] };
  try {
    const res = await fetch("https://www.google.com/recaptcha/api/siteverify", {
      method: "POST",
      body,
      signal: AbortSignal.timeout(5000),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    data = await res.json();
  } catch (err) {
    return { ok: false, reason: "request-failed", errorCodes: [String(err)] };
  }

  const info = { score: data.score, errorCodes: data["error-codes"] };
  if (!data.success) return { ok: false, reason: "rejected", ...info };
  if (data.action !== opts.action) return { ok: false, reason: "action-mismatch", ...info };
  if (opts.hostnames && !opts.hostnames.includes(data.hostname ?? "")) return { ok: false, reason: "hostname-mismatch", ...info };
  if ((data.score ?? 0) < (opts.minScore ?? 0.5)) return { ok: false, reason: "low-score", ...info };
  return { ok: true, ...info };
}
