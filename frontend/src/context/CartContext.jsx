import { createContext, useCallback, useContext, useRef, useState } from "react";

const CartContext = createContext(null);
export const useCart = () => useContext(CartContext);

export function CartProvider({ children }) {
  const [items, setItems] = useState(() => {
    try { return JSON.parse(localStorage.getItem("distro_cart") || "[]"); } catch { return []; }
  });
  const itemsRef = useRef(items);

  const persist = (next) => {
    itemsRef.current = next;
    setItems(next);
    localStorage.setItem("distro_cart", JSON.stringify(next));
  };

  const addItem = (product, quantity) => {
    const fresh = {
      name: product.name, image: product.image,
      supplier_id: product.supplier_id, supplier_name: product.supplier_name,
      moq: product.moq, tier_pricing: product.tier_pricing, price_per_unit: product.price_per_unit,
      base_price: product.base_price, active_offer: product.active_offer,
      active_offer_applied: product.active_offer_applied, is_promo: product.is_promo,
      active_promotion: product.active_promotion, can_order: product.can_order,
      order_blocked: product.order_blocked, order_block_reason: product.order_block_reason,
      order_blocked_debt_amount: product.order_blocked_debt_amount, stock: product.stock,
    };
    const existing = items.find((i) => i.product_id === product.id);
    let next;
    if (existing) {
      next = items.map((i) => i.product_id === product.id ? { ...i, ...fresh, quantity: i.quantity + quantity } : i);
    } else {
      next = [...items, { product_id: product.id, ...fresh, quantity }];
    }
    persist(next);
  };

  const addItems = (products) => {
    let next = [...items];
    for (const p of products) {
      const fresh = {
        product_id: p.id, name: p.name, image: p.image,
        supplier_id: p.supplier_id, supplier_name: p.supplier_name,
        moq: p.moq, tier_pricing: p.tier_pricing, price_per_unit: p.price_per_unit,
        base_price: p.base_price, active_offer: p.active_offer,
        active_offer_applied: p.active_offer_applied, is_promo: p.is_promo,
        active_promotion: p.active_promotion, can_order: p.can_order,
        order_blocked: p.order_blocked, order_block_reason: p.order_block_reason,
        order_blocked_debt_amount: p.order_blocked_debt_amount, stock: p.stock,
      };
      const idx = next.findIndex((i) => i.product_id === p.id);
      if (idx >= 0) next[idx] = { ...next[idx], ...fresh, quantity: next[idx].quantity + p.quantity };
      else next.push({ ...fresh, quantity: p.quantity });
    }
    persist(next);
  };

  const updateQty = (product_id, quantity) => {
    persist(items.map((i) => i.product_id === product_id ? { ...i, quantity } : i));
  };
  const refreshProducts = useCallback((products) => {
    const byId = new Map(products.map((product) => [product.id, product]));
    const next = itemsRef.current.map((item) => {
        const fresh = byId.get(item.product_id);
        if (!fresh) return item;
        return {
          ...item,
          name: fresh.name,
          image: fresh.image,
          supplier_id: fresh.supplier_id,
          supplier_name: fresh.supplier_name,
          moq: fresh.moq,
          stock: fresh.stock,
          price_per_unit: fresh.price_per_unit,
          tier_pricing: fresh.tier_pricing || [],
          base_price: fresh.base_price,
          active_offer: fresh.active_offer,
          active_offer_applied: fresh.active_offer_applied,
          is_promo: fresh.is_promo,
          active_promotion: fresh.active_promotion,
          can_order: fresh.can_order,
          order_blocked: fresh.order_blocked,
          order_block_reason: fresh.order_block_reason,
          order_blocked_debt_amount: fresh.order_blocked_debt_amount,
          minimum_order_enabled: fresh.minimum_order_enabled,
          minimum_order_amount: fresh.minimum_order_amount,
          consignment_enabled: fresh.consignment_enabled,
          consignment_credit_limit: fresh.consignment_credit_limit,
          consignment_payment_due_days: fresh.consignment_payment_due_days,
        };
      });
    persist(next);
  }, []);
  const removeItem = (product_id) => persist(items.filter((i) => i.product_id !== product_id));
  const clear = () => persist([]);
  const count = items.reduce((s, i) => s + i.quantity, 0);

  return (
    <CartContext.Provider value={{ items, addItem, addItems, updateQty, refreshProducts, removeItem, clear, count }}>
      {children}
    </CartContext.Provider>
  );
}
