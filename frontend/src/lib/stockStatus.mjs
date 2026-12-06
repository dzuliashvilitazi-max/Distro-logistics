export function stockStatus(stock) {
  if ((typeof stock !== "number" && typeof stock !== "string") || (typeof stock === "string" && !stock.trim())) return "unknown";
  const quantity = Number(stock);
  if (!Number.isFinite(quantity) || quantity < 0) return "unknown";
  if (quantity === 0) return "out";
  return quantity < 50 ? "low" : "in";
}

export function canAddStock(stock, quantity, existing = 0) {
  const status = stockStatus(stock);
  return status !== "unknown" && status !== "out"
    && Number.isInteger(quantity) && quantity > 0
    && Number.isInteger(existing) && existing >= 0
    && existing + quantity <= Number(stock);
}
