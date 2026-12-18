export function groupCartItemsBySupplier(lines) {
  const bySupplier = new Map();
  for (const line of lines) {
    if (!bySupplier.has(line.supplier_id)) bySupplier.set(line.supplier_id, {
      id: line.supplier_id,
      name: line.supplier_name,
      lines: [],
      subtotal: 0,
      subtotalCents: 0,
      minimum: line.minimum_order_enabled && line.minimum_order_amount != null
        ? Math.round(Number(line.minimum_order_amount) * 100) : null,
      consignmentEnabled: line.consignment_enabled === true,
      consignmentCreditLimit: line.consignment_credit_limit,
      consignmentPaymentDueDays: line.consignment_payment_due_days,
    });
    const group = bySupplier.get(line.supplier_id);
    group.lines.push(line);
    group.subtotal += line.subtotal;
    group.subtotalCents += Math.round(line.subtotal * 100);
  }
  return [...bySupplier.values()];
}

export function isBelowMinimumOrder(group) {
  return group.minimum !== null && group.subtotalCents < group.minimum;
}
