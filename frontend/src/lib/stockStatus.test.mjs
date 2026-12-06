import { test } from "node:test";
import assert from "node:assert/strict";
import { canAddStock, stockStatus } from "./stockStatus.mjs";

test("stock status distinguishes unavailable and missing quantities at the existing threshold", () => {
  for (const value of [null, undefined, "", " ", false, [], NaN, -1]) assert.equal(stockStatus(value), "unknown");
  assert.equal(stockStatus(0), "out");
  assert.equal(stockStatus(1), "low");
  assert.equal(stockStatus(49), "low");
  assert.equal(stockStatus(50), "in");
});

test("adding includes the quantity already in the cart", () => {
  assert.equal(canAddStock(5, 3, 2), true);
  assert.equal(canAddStock(5, 4, 2), false);
  assert.equal(canAddStock(0, 1), false);
  assert.equal(canAddStock(null, 1), false);
  assert.equal(canAddStock(5, 1.5), false);
});
