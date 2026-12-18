import test from "node:test";
import assert from "node:assert/strict";
import { creditTermsForm, parseCreditTerms } from "./creditTerms.mjs";

test("unlimited credit and no deadline round-trip without becoming zero", () => {
  assert.deepEqual(parseCreditTerms(creditTermsForm({
    credit_limit: null, payment_due_days: null,
  })), { credit_limit: null, payment_due_days: null });
});

test("zero credit and custom deadlines round-trip", () => {
  assert.deepEqual(parseCreditTerms(creditTermsForm({
    credit_limit: 0, payment_due_days: 45,
  })), { credit_limit: 0, payment_due_days: 45 });
});

test("invalid limits and deadlines are rejected", () => {
  for (const terms of [
    { credit_limit: "-1", payment_due_days: "" },
    { credit_limit: "1.001", payment_due_days: "" },
    { credit_limit: "", payment_due_days: "0" },
    { credit_limit: "", payment_due_days: "366" },
  ]) assert.throws(() => parseCreditTerms(terms), RangeError);
});
