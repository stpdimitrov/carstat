import { test } from "node:test";
import assert from "node:assert/strict";
import { verifyRecaptcha } from "../dist/server.js";

const google = (data, status = 200) => {
  globalThis.fetch = async () => new Response(JSON.stringify(data), { status });
};
const opts = { secret: "s", action: "login", hostnames: ["carstat.app"] };
const good = { success: true, score: 0.9, action: "login", hostname: "carstat.app" };

test("passes a good token", async () => {
  google(good);
  assert.deepEqual(await verifyRecaptcha("t", opts), { ok: true, score: 0.9, errorCodes: undefined });
});

test("fails closed", async () => {
  const cases = [
    [null, good, "missing-token"],
    ["t", { success: false, "error-codes": ["timeout-or-duplicate"] }, "rejected"],
    ["t", { ...good, action: "signup" }, "action-mismatch"],
    ["t", { ...good, hostname: "evil.com" }, "hostname-mismatch"],
    ["t", { ...good, score: 0.3 }, "low-score"],
    ["t", { ...good, score: undefined }, "low-score"],
  ];
  for (const [token, data, reason] of cases) {
    google(data);
    const r = await verifyRecaptcha(token, opts);
    assert.equal(r.ok, false);
    assert.equal(r.reason, reason);
  }
  google(good, 500);
  assert.equal((await verifyRecaptcha("t", opts)).reason, "request-failed");
  globalThis.fetch = async () => { throw new Error("offline"); };
  assert.equal((await verifyRecaptcha("t", opts)).reason, "request-failed");
});

test("respects minScore", async () => {
  google({ ...good, score: 0.3 });
  assert.equal((await verifyRecaptcha("t", { ...opts, minScore: 0.2 })).ok, true);
});
