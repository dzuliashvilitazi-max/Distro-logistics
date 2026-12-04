"use strict";

const { sendWhatsAppOrderAlert } = require("../services/whatsappService");

async function notifyNewOrder(order, store, distributor) {
  try {
    return await sendWhatsAppOrderAlert(distributor?.phone, { order, store });
  } catch (error) {
    console.error(`[orders] WhatsApp notification error: ${error.message}`);
    return false;
  }
}

// POST /notify/new-order — invoked by the Distro API after an order is stored.
async function newOrderHandler(req, res) {
  const { order, store, distributor } = req.body || {};
  if (!order?.id || !distributor?.phone) {
    return res.status(400).json({ error: "order.id and distributor.phone are required" });
  }
  const sent = await notifyNewOrder(order, store, distributor);
  if (!sent) return res.status(502).json({ sent: false, error: "WhatsApp delivery failed" });
  return res.status(200).json({ sent: true });
}

module.exports = { notifyNewOrder, newOrderHandler };
