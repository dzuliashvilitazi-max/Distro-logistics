export function creditTermsForm(credit) {
  return {
    credit_limit: credit.credit_limit == null ? "" : String(credit.credit_limit),
    payment_due_days: credit.payment_due_days == null ? "" : String(credit.payment_due_days),
  };
}

export function parseCreditTerms(terms) {
  const rawLimit = terms.credit_limit.trim();
  const rawDays = terms.payment_due_days.trim();
  const creditLimit = rawLimit ? Number(rawLimit) : null;
  const dueDays = rawDays ? Number(rawDays) : null;
  if ((rawLimit && (!/^\d+(?:\.\d{1,2})?$/.test(rawLimit) || !Number.isFinite(creditLimit) || creditLimit > 100000000))
      || (rawDays && (!/^\d+$/.test(rawDays) || !Number.isInteger(dueDays) || dueDays < 1 || dueDays > 365))) {
    throw new RangeError("Invalid credit terms");
  }
  return { credit_limit: creditLimit, payment_due_days: dueDays };
}
