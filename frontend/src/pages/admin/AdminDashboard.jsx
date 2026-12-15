import { useCallback, useEffect, useState } from "react";
import { api, requestErrorMessage } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { useI18n } from "@/context/I18nContext";
import { DollarSign, ShoppingBag, CheckCircle2, Percent, Store, Warehouse, Clock } from "lucide-react";
import { cn } from "@/lib/utils";
import { Input } from "@/components/ui/input";
import { ChartCard, RevenueChart } from "@/components/analytics/AnalyticsCharts";

function Metric({ icon: Icon, label, value, accent, testid }) {
  return (
    <div data-testid={testid} className="rounded-xl border border-border bg-card p-5">
      <div className="flex items-center justify-between">
        <span className="font-mono text-[11px] uppercase tracking-wider text-muted-foreground">{label}</span>
        <div className={cn("flex h-9 w-9 items-center justify-center rounded-lg", accent)}><Icon className="h-4.5 w-4.5" style={{ width: 18, height: 18 }} /></div>
      </div>
      <p className="mt-3 text-2xl font-extrabold lg:text-3xl">{value}</p>
    </div>
  );
}

export default function AdminDashboard() {
  const { t } = useI18n();
  const [a, setA] = useState(null);
  const [settings, setSettings] = useState(null);
  const [error, setError] = useState("");
  const [summary, setSummary] = useState(null);
  const [series, setSeries] = useState(null);
  const [reportError, setReportError] = useState("");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const load = useCallback(() => {
    setError("");
    api.get("/analytics/admin").then((r) => setA(r.data)).catch((err) => setError(requestErrorMessage(err)));
    api.get("/settings").then((r) => setSettings(r.data)).catch(() => setSettings(null));
  }, []);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    const controller = new AbortController();
    const params = { ...(start ? { start_date: start } : {}), ...(end ? { end_date: end } : {}) };
    setReportError("");
    setSummary(null);
    setSeries(null);
    Promise.all([
      api.get("/admin/dashboard-summary", { params, signal: controller.signal }),
      api.get("/admin/analytics/overview", { params: { granularity: "daily", days: 30, ...params }, signal: controller.signal }),
    ]).then(([totals, chart]) => {
      setSummary(totals.data);
      setSeries(chart.data.series);
    }).catch((err) => {
      if (!controller.signal.aborted) { setSummary(null); setSeries(null); setReportError(requestErrorMessage(err)); }
    });
    return () => controller.abort();
  }, [start, end]);
  if (error && !a) {
    return (
      <div className="rounded-xl border border-border bg-card p-8 text-center" data-testid="admin-dashboard-error">
        <p className="text-sm text-muted-foreground">{error}</p>
        <Button className="mt-4" variant="outline" onClick={load}>{t("common.retry")}</Button>
      </div>
    );
  }
  if (!a) return <div className="h-64 animate-pulse rounded-xl bg-secondary" />;

  const feeValue = Number(settings?.fee_value);
  const feeSuffix = !settings || Number.isNaN(feeValue) ? ""
    : ` (${settings.fee_type === "fixed" ? `₾${feeValue}` : `${feeValue}%`})`;

  return (
    <div>
      <h1 className="mb-6 text-2xl font-bold tracking-tight sm:text-3xl">{t("adm.title")}</h1>
      <div className="mb-6 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Metric icon={DollarSign} label={t("adm.totalGMV")} value={`₾${a.gmv.toLocaleString()}`} accent="bg-delivered/15 text-delivered" testid="admin-gmv" />
        <Metric icon={ShoppingBag} label={t("adm.totalOrders")} value={a.total_orders} accent="bg-primary/15 text-primary" testid="admin-orders" />
        <Metric icon={CheckCircle2} label={t("adm.fulfillmentRate")} value={`${a.fulfillment_rate}%`} accent="bg-delivered/15 text-delivered" testid="admin-fulfillment" />
        <Metric icon={Percent} label={`${t("adm.platformFees")}${feeSuffix}`} value={`₾${a.fee_revenue.toLocaleString()}`} accent="bg-processing/15 text-processing" testid="admin-fees" />
      </div>
      <div className="grid gap-4 sm:grid-cols-3">
        <Metric icon={Store} label={t("adm.retailers")} value={a.retailers} accent="bg-info/15 text-info" testid="admin-retailers" />
        <Metric icon={Warehouse} label={t("adm.suppliers")} value={a.suppliers} accent="bg-info/15 text-info" testid="admin-suppliers" />
        <Metric icon={Clock} label={t("adm.pendingApprovals")} value={a.pending_suppliers} accent="bg-processing/15 text-processing" testid="admin-pending" />
      </div>
      <div className="mt-8 flex flex-wrap items-end gap-3">
        <h2 className="mr-auto text-xl font-bold">პლატფორმის დეტალური მაჩვენებლები</h2>
        <label className="text-xs">დან<Input type="date" value={start} onChange={(event) => setStart(event.target.value)} /></label>
        <label className="text-xs">მდე<Input type="date" value={end} onChange={(event) => setEnd(event.target.value)} /></label>
      </div>
      {reportError && <p role="alert" className="mt-4 text-sm text-destructive">{reportError}</p>}
      {summary && <div className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <Metric icon={Store} label="მომხმარებლები (სულ)" value={summary.total_users} accent="bg-info/15 text-info" />
        <Metric icon={Warehouse} label="აქტიური დისტრიბუტორები" value={summary.active_suppliers} accent="bg-info/15 text-info" />
        <Metric icon={Store} label="აქტიური ბიზნეს ობიექტები" value={summary.active_stores} accent="bg-info/15 text-info" />
        <Metric icon={Clock} label="მოლოდინში რეგისტრაციები" value={summary.pending_registrations} accent="bg-processing/15 text-processing" />
        <Metric icon={ShoppingBag} label="შეკვეთები (არჩეული პერიოდი)" value={summary.total_orders} accent="bg-primary/15 text-primary" />
        <Metric icon={DollarSign} label="ბრუნვა (არჩეული პერიოდი)" value={`₾${summary.sales.toLocaleString()}`} accent="bg-delivered/15 text-delivered" />
        <Metric icon={Percent} label="დასრულებული შეკვეთების საკომისიო (პერიოდი)" value={`₾${summary.delivered_commission.toLocaleString()}`} accent="bg-processing/15 text-processing" />
        <Metric icon={CheckCircle2} label="გადახდილი საკომისიო (სულ)" value={`₾${summary.paid_commission_all_time.toLocaleString()}`} accent="bg-delivered/15 text-delivered" />
        <Metric icon={Clock} label="გადაუხდელი ინვოისები (სულ)" value={`₾${summary.unpaid_invoices_all_time.toLocaleString()}`} accent="bg-processing/15 text-processing" />
        <Metric icon={Clock} label="არაინვოისირებული საკომისიო (სულ)" value={`₾${summary.unbilled_delivered_all_time.toLocaleString()}`} accent="bg-processing/15 text-processing" />
      </div>}
      {series && <div className="mt-5"><ChartCard title="დღიური ბრუნვა და საკომისიო"><RevenueChart data={series} /></ChartCard></div>}
    </div>
  );
}
