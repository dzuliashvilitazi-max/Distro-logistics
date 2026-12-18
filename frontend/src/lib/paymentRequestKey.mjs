export async function paymentRequestKey(storage, cryptoApi, userId, orderId, payment) {
  const payload = JSON.stringify({
    amount: payment.amount, method: payment.method,
    reference: payment.reference || "", note: payment.note || "",
  });
  const digest = await cryptoApi.subtle.digest("SHA-256", new TextEncoder().encode(payload));
  const fingerprint = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  const storageKey = `distro-order-payment:${JSON.stringify([userId, orderId, fingerprint])}`;
  let key = storage.getItem(storageKey);
  if (!key) {
    key = cryptoApi.randomUUID();
    storage.setItem(storageKey, key);
  }
  return { key, storageKey };
}
