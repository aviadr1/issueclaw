import assert from "node:assert/strict";
import { test } from "node:test";
import { HOUR, nextHour } from "../store.js";
import { event, harness } from "./harness.js";

const rest = (h, batch, extra = { retry_hours: 24 }) =>
  h.api("ack", { token: batch.token, results: [{ key: batch.items[0].key, success: false, ...extra }] });
const retryAt = async (h) => (await h.db.prepare("SELECT retry_at FROM work").first()).retry_at;
const newer = event("1", { createdAt: "2026-09-13T01:00:00Z" });

test("a resting record stays pending, waits a day and wakes on its next edit", async (t) => {
  const h = await harness(t);
  await h.send(event());
  const batch = await (await h.api("claim")).json();
  const before = Date.now();
  assert.equal((await rest(h, batch)).status, 200);
  assert.ok(await retryAt(h) >= nextHour(before) + 23 * HOUR);
  assert.equal((await (await h.api("status")).json()).pending, 1);
  assert.equal((await h.api("claim")).status, 204);
  await h.send(newer);
  assert.equal((await (await h.api("claim")).json()).items.length, 1);
});

test("an edit during the lease is not put to rest with the failure it follows", async (t) => {
  const h = await harness(t);
  await h.send(event());
  const batch = await (await h.api("claim")).json();
  await h.send(newer);
  assert.equal((await rest(h, batch)).status, 200);
  assert.ok(await retryAt(h) <= nextHour(Date.now()));
});

for (const extra of [{ retry_hours: 0 }, { retry_hours: 25 }, { retry_hours: 1.5 }, { retry_hours: "2" }, { retry_hours: null },
  { retry_hours: 2, deferred: true }, { retry_hours: 2, success: true }]) {
  test(`invalid rest cannot alter a lease: ${JSON.stringify(extra)}`, async (t) => {
    const h = await harness(t);
    await h.send(event());
    const batch = await (await h.api("claim")).json();
    assert.equal((await rest(h, batch, extra)).status, 400);
    assert.equal((await h.ack(batch)).status, 200);
  });
}
