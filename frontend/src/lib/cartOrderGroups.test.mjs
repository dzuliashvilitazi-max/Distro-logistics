import assert from "node:assert/strict";
import test from "node:test";
import { groupCartItemsBySupplier, isBelowMinimumOrder } from "./cartOrderGroups.mjs";

test("minimums are evaluated per distributor using rounded line totals", () => {
  const groups = groupCartItemsBySupplier([
    { supplier_id: "a", subtotal: 0.1, minimum_order_enabled: true, minimum_order_amount: "0.30" },
    { supplier_id: "a", subtotal: 0.2, minimum_order_enabled: true, minimum_order_amount: "0.30" },
    { supplier_id: "b", subtotal: 199.99, minimum_order_enabled: true, minimum_order_amount: "200.00" },
  ]);
  assert.equal(groups[0].subtotalCents, 30);
  assert.equal(isBelowMinimumOrder(groups[0]), false);
  assert.equal(groups[1].subtotalCents, 19999);
  assert.equal(isBelowMinimumOrder(groups[1]), true);
});

test("disabled or unspecified minimums do not block checkout", () => {
  const groups = groupCartItemsBySupplier([
    { supplier_id: "a", subtotal: 1, minimum_order_enabled: false, minimum_order_amount: "200.00" },
    { supplier_id: "b", subtotal: 1, minimum_order_enabled: true, minimum_order_amount: null },
  ]);
  assert.equal(groups.some(isBelowMinimumOrder), false);
});
