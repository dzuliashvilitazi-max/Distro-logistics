import { Fragment, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, requestErrorMessage } from "@/lib/api";
import { useI18n } from "@/context/I18nContext";
import { StatusBadge } from "@/components/StatusBadge";
import { LogoAvatar } from "@/components/BusinessLogo";
import { ClipboardList, CreditCard, Banknote, FileClock, SlidersHorizontal } from "lucide-react";
import { cn } from "@/lib/utils";

const PAY_ICON = { cash: Banknote, card: CreditCard, tbc: CreditCard, bog: CreditCard, consignment: FileClock, bank_transfer: Banknote };
const STATUSES = ["Pending Payment", "Pending", "Processing", "In Transit", "Delivered", "Cancelled"];
const PAGE_SIZE = 50;
const EMPTY_FILTERS = { date: "", dateFrom: "", dateTo: "", payment: "", status: "", supplier: "", retailer: "" };
const controlClass = "h-10 w-full rounded-md border border-input bg-background px-3 text-sm";

function dateBounds(filters) {
  if (filters.date === "custom") return {
    ...(filters.dateFrom ? { date_from: filters.dateFrom } : {}),
    ...(filters.dateTo ? { date_to: filters.dateTo } : {}),
  };
  if (!filters.date) return {};
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Tbilisi", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date());
  const part = (type) => parts.find((item) => item.type === type).value;
  const today = `${part("year")}-${part("month")}-${part("day")}`;
  const end = new Date(`${today}T00:00:00Z`);
  if (filters.date === "yesterday") end.setUTCDate(end.getUTCDate() - 1);
  const start = new Date(end);
  if (filters.date === "7") start.setUTCDate(start.getUTCDate() - 6);
  if (filters.date === "30") start.setUTCDate(start.getUTCDate() - 29);
  return { date_from: start.toISOString().slice(0, 10), date_to: end.toISOString().slice(0, 10) };
}

export function PaymentBadge({ method }) {
  const { t } = useI18n();
  const m = method || "cash";
  const Icon = PAY_ICON[m] || Banknote;
  const color = m === "card" ? "bg-info/10 text-info border-info/30"
    : m === "consignment" ? "bg-processing/10 text-processing border-processing/30"
    : m === "bank_transfer" ? "bg-amber-500/10 text-amber-600 border-amber-500/30"
    : ["tbc", "bog"].includes(m) ? "bg-highlight/10 text-highlight border-highlight/30"
    : "bg-emerald-500/10 text-emerald-500 border-emerald-500/30";
  return (
    <span data-testid={`payment-badge-${m}`} className={cn("inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold", color)}>
      <Icon className="h-3.5 w-3.5" /> {t(`payment.${m}`)}
    </span>
  );
}

export default function AdminOrders() {
  const { t } = useI18n();
  const [orders, setOrders] = useState([]);
  const [expanded, setExpanded] = useState(null);
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedOrderId = searchParams.get("order");
  const [search, setSearch] = useState("");
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [options, setOptions] = useState({ suppliers: [], retailers: [] });
  const [optionsError, setOptionsError] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(0);
  const [retry, setRetry] = useState(0);
  const invalidDateRange = filters.date === "custom" && filters.dateFrom && filters.dateTo && filters.dateFrom > filters.dateTo;

  useEffect(() => {
    const controller = new AbortController();
    api.get("/admin/order-filter-options", { signal: controller.signal })
      .then((r) => { setOptions(r.data); setOptionsError(""); })
      .catch((err) => { if (!controller.signal.aborted) setOptionsError(requestErrorMessage(err)); });
    return () => controller.abort();
  }, [retry]);
  useEffect(() => {
    if (invalidDateRange) {
      setLoading(false);
      return undefined;
    }
    const controller = new AbortController();
    let inFlight = false;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const searchStatuses = search.trim()
          ? STATUSES.filter((status) => t(`status.${status}`).toLocaleLowerCase().includes(search.trim().toLocaleLowerCase())).join(",")
          : "";
        const r = await api.get("/admin/orders", { signal: controller.signal, params: {
          search: search.trim(), search_statuses: searchStatuses, status: filters.status,
          payment: filters.payment, supplier_id: filters.supplier, retailer_id: filters.retailer,
          ...dateBounds(filters), order_id: requestedOrderId || "", limit: PAGE_SIZE, offset: page * PAGE_SIZE,
        } });
        if (controller.signal.aborted) return;
        setOrders(r.data.orders);
        setTotal(r.data.total);
        setError("");
        if (page > 0 && page * PAGE_SIZE >= r.data.total) setPage(Math.max(0, Math.ceil(r.data.total / PAGE_SIZE) - 1));
      }
      catch (err) { if (!controller.signal.aborted) setError(requestErrorMessage(err)); }
      finally { inFlight = false; }
      if (!controller.signal.aborted) setLoading(false);
    };
    setLoading(true);
    setError("");
    const timer = setTimeout(load, 300);
    const iv = setInterval(load, 15000);
    return () => { controller.abort(); clearTimeout(timer); clearInterval(iv); };
  }, [search, filters, page, requestedOrderId, retry, t, invalidDateRange]);
  useEffect(() => {
    if (!requestedOrderId || !orders.some((order) => order.id === requestedOrderId)) return undefined;
    setExpanded(requestedOrderId);
    const timer = setTimeout(() => {
      document.getElementById(`admin-order-${requestedOrderId}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 0);
    return () => clearTimeout(timer);
  }, [orders, requestedOrderId]);

  const updateFilter = (key, value) => {
    setFilters((current) => ({ ...current, [key]: value }));
    setPage(0);
    if (requestedOrderId) setSearchParams((current) => { const next = new URLSearchParams(current); next.delete("order"); return next; });
  };
  const clear = () => {
    setSearch("");
    setFilters(EMPTY_FILTERS);
    setPage(0);
    setExpanded(null);
    if (requestedOrderId) setSearchParams((current) => { const next = new URLSearchParams(current); next.delete("order"); return next; });
  };
  return (
    <div>
      <h1 className="mb-6 text-2xl font-bold tracking-tight sm:text-3xl">{t("orders.allOrders")}</h1>
      <div className="mb-4 space-y-3">
        <div className="flex flex-col gap-2 sm:flex-row">
          <input type="search" aria-label={t("adminOrders.search")} placeholder={t("adminOrders.search")} value={search}
            className={cn(controlClass, "min-w-0 flex-1")}
            onChange={(event) => { setSearch(event.target.value); setPage(0); if (requestedOrderId) setSearchParams((current) => { const next = new URLSearchParams(current); next.delete("order"); return next; }); }} />
          <button type="button" aria-expanded={filtersOpen} aria-controls="admin-order-filters" onClick={() => setFiltersOpen(!filtersOpen)}
            className="inline-flex h-10 items-center justify-center gap-2 rounded-md border border-input px-4 text-sm font-medium"><SlidersHorizontal className="h-4 w-4" />{t("adminOrders.filters")}</button>
          <button type="button" onClick={clear} className="h-10 rounded-md border border-input px-4 text-sm font-medium">{t("adminOrders.clear")}</button>
        </div>
        {filtersOpen && <div id="admin-order-filters" className="grid gap-3 rounded-xl border border-border bg-card p-4 sm:grid-cols-2 lg:grid-cols-3">
          <label className="space-y-1 text-sm"><span>{t("adminOrders.date")}</span><select className={controlClass} value={filters.date} onChange={(e) => updateFilter("date", e.target.value)}>
            <option value="">{t("adminOrders.all")}</option><option value="today">{t("adminOrders.today")}</option><option value="yesterday">{t("adminOrders.yesterday")}</option><option value="7">{t("adminOrders.last7")}</option><option value="30">{t("adminOrders.last30")}</option><option value="custom">{t("adminOrders.custom")}</option>
          </select></label>
          {filters.date === "custom" && <>
            <label className="space-y-1 text-sm"><span>{t("adminOrders.from")}</span><input type="date" className={controlClass} value={filters.dateFrom} onChange={(e) => updateFilter("dateFrom", e.target.value)} /></label>
            <label className="space-y-1 text-sm"><span>{t("adminOrders.to")}</span><input type="date" className={controlClass} value={filters.dateTo} onChange={(e) => updateFilter("dateTo", e.target.value)} /></label>
          </>}
          <label className="space-y-1 text-sm"><span>{t("adminOrders.paymentStatus")}</span><select className={controlClass} value={filters.payment} onChange={(e) => updateFilter("payment", e.target.value)}>
            <option value="">{t("adminOrders.all")}</option><option value="paid">{t("pay.PAID")}</option><option value="unpaid">{t("pay.UNPAID")}</option><option value="partial">{t("pay.PARTIAL")}</option>
          </select></label>
          <label className="space-y-1 text-sm"><span>{t("adminOrders.orderStatus")}</span><select className={controlClass} value={filters.status} onChange={(e) => updateFilter("status", e.target.value)}>
            <option value="">{t("adminOrders.all")}</option>{STATUSES.map((status) => <option key={status} value={status}>{t(`status.${status}`)}</option>)}
          </select></label>
          <label className="space-y-1 text-sm"><span>{t("orders.supplier")}</span><select className={controlClass} value={filters.supplier} onChange={(e) => updateFilter("supplier", e.target.value)}>
            <option value="">{t("adminOrders.all")}</option>{options.suppliers.map((option) => <option key={option.id} value={option.id}>{option.name}</option>)}
          </select></label>
          <label className="space-y-1 text-sm"><span>{t("orders.retailer")}</span><select className={controlClass} value={filters.retailer} onChange={(e) => updateFilter("retailer", e.target.value)}>
            <option value="">{t("adminOrders.all")}</option>{options.retailers.map((option) => <option key={option.id} value={option.id}>{option.name}</option>)}
          </select></label>
        </div>}
        {optionsError && <p role="alert" className="text-sm text-destructive">{t("adminOrders.optionsError")} {optionsError} <button type="button" className="underline" onClick={() => setRetry((n) => n + 1)}>{t("common.retry")}</button></p>}
        {invalidDateRange && <p role="alert" className="text-sm text-destructive">{t("adminOrders.invalidDate")}</p>}
        {error && <p role="alert" className="text-sm text-destructive">{error} <button type="button" className="underline" onClick={() => setRetry((n) => n + 1)}>{t("common.retry")}</button></p>}
      </div>
      {loading ? <p role="status" className="py-8 text-sm text-muted-foreground">{t("adminOrders.loading")}</p> : invalidDateRange || error ? null : orders.length === 0 ? (
        <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-border py-20 text-center"><ClipboardList className="h-10 w-10 text-muted-foreground" /><p className="mt-3 text-sm text-muted-foreground">{t("orders.noOrdersView")}</p></div>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-border bg-card">
          <table className="w-full text-sm">
            <thead className="border-b border-border bg-secondary/50"><tr className="text-left font-mono text-[11px] uppercase tracking-wider text-muted-foreground">
              <th className="px-4 py-3">{t("orders.order")}</th><th className="px-4 py-3">{t("orders.retailer")}</th><th className="px-4 py-3">{t("orders.supplier")}</th>
              <th className="px-4 py-3">{t("orders.payment")}</th><th className="px-4 py-3">{t("common.status")}</th><th className="px-4 py-3 text-right">{t("common.total")}</th>
            </tr></thead>
            <tbody>
              {orders.map((o) => (
                <Fragment key={o.id}>
                  <tr id={`admin-order-${o.id}`} data-testid={`admin-order-${o.id}`} className="border-b border-border/50 last:border-0">
                    <td className="px-4 py-3 font-mono font-bold">
                      <button type="button" className="text-left hover:text-primary" onClick={() => setExpanded(expanded === o.id ? null : o.id)}>{o.order_no}</button>
                    </td>
                    <td className="px-4 py-3">{o.retailer_name}</td>
                    <td className="px-4 py-3 text-muted-foreground"><span className="flex items-center gap-2"><LogoAvatar logo={o.supplier_logo} name={o.supplier_name} className="h-6 w-6 shrink-0 text-xs" />{o.supplier_name}</span></td>
                    <td className="px-4 py-3"><PaymentBadge method={o.payment_method} /></td>
                    <td className="px-4 py-3"><StatusBadge status={o.status} /></td>
                    <td className="px-4 py-3 text-right font-bold">₾{o.total.toFixed(2)}</td>
                  </tr>
                  {expanded === o.id && (
                    <tr className="border-b border-border bg-secondary/30" data-testid={`admin-order-details-${o.id}`}>
                      <td colSpan={6} className="space-y-2 px-4 py-4">
                        <p>{t("orders.deliverTo")}: {o.delivery_address} · {t("orders.window")}: {o.delivery_window}</p>
                        <div className="space-y-1">
                          {o.items.map((item) => (
                            <p key={item.product_id} className="text-muted-foreground">
                              {item.name} — {item.quantity} × ₾{item.unit_price.toFixed(2)}
                            </p>
                          ))}
                        </div>
                        {o.notes && <p>{t("orders.notes")}: {o.notes}</p>}
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {!loading && !error && !invalidDateRange && total > 0 && <div className="mt-4 flex flex-wrap items-center justify-between gap-3 text-sm">
        <span>{page * PAGE_SIZE + 1}–{Math.min((page + 1) * PAGE_SIZE, total)} / {total}</span>
        <div className="flex gap-2">
          <button type="button" disabled={page === 0} onClick={() => setPage((n) => n - 1)} className="rounded-md border border-input px-3 py-2 disabled:opacity-40">{t("adminOrders.previous")}</button>
          <button type="button" disabled={(page + 1) * PAGE_SIZE >= total} onClick={() => setPage((n) => n + 1)} className="rounded-md border border-input px-3 py-2 disabled:opacity-40">{t("adminOrders.next")}</button>
        </div>
      </div>}
    </div>
  );
}
