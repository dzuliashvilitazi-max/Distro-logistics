import test from "node:test";
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { paymentRequestKey } from "./paymentRequestKey.mjs";

test("payment retries reuse a key while distinct or completed payments get new keys", async () => {
  const entries = new Map();
  const storage = {
    getItem: (key) => entries.get(key),
    setItem: (key, value) => entries.set(key, value),
    removeItem: (key) => entries.delete(key),
  };
  const payment = { amount: 20, method: "cash", note: "private note" };
  const first = await paymentRequestKey(storage, webcrypto, "supplier", "order", payment);
  const retry = await paymentRequestKey(storage, webcrypto, "supplier", "order", payment);
  assert.equal(first.key, retry.key);
  assert.ok(!first.storageKey.includes(payment.note));
  const other = await paymentRequestKey(storage, webcrypto, "supplier", "order", { ...payment, amount: 30 });
  assert.notEqual(first.key, other.key);
  storage.removeItem(first.storageKey);
  const next = await paymentRequestKey(storage, webcrypto, "supplier", "order", payment);
  assert.notEqual(first.key, next.key);
});
