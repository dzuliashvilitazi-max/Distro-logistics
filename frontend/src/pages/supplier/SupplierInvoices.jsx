import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, formatApiError } from "@/lib/api";
import { useI18n } from "@/context/I18nContext";
import { StatusBadge } from "@/components/StatusBadge";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FileText, Download, AlertTriangle, CreditCard, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { toast } from "sonner";

const money = (v) => `\u20be${Number(v || 0).toFixed(2)}`;

export default function SupplierInvoices() {
  const { t, lang } = useI18n();
  const [invoices, setInvoices] = useState(null);
  const [summary, setSummary] = useState(null);
  const [filter, setFilter] = useState("all");
  const [downloading, setDownloading] = useState("");
  const [paying, setPaying] = useState("");
  const [paymentTarget, setPaymentTarget] = useState(null);
  const [gateway, setGateway] = useState("tbc");
  const [paymentStatus, setPaymentStatus] = useState("");
  const [loadError, setLoadError] = useState("");
  const paymentCheckErrorShown = useRef(false);
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedInvoiceId = searchParams.get("invoice");
  const paymentId = searchParams.get("payment_id");
  const paymentGateway = searchParams.get("payment_gateway") === "bog" ? "bog" : "tbc";

  const load = async () => {
    try {
      const [invoiceResult, summaryResult] = await Promise.all([
        api.get("/invoices"), api.get("/supplier/billing/summary").catch(() => null),
      ]);
      setInvoices(invoiceResult.data);
      if (summaryResult) setSummary(summaryResult.data);
      setLoadError("");
    } catch (error) {
      setInvoices((current) => current || []);
      setLoadError(formatApiError(error.response?.data?.detail) || t("bill.loadError"));
    }
  };
  useEffect(() => { load(); }, []);
  useEffect(() => {
    api.get("/settings").then(({ data }) => {
      setGateway(["tbc", "bog"].includes(data.payment_provider) ? data.payment_provider : "");
    }).catch(() => setGateway(""));
  }, []);
  useEffect(() => {
    if (!requestedInvoiceId || !invoices?.some((invoice) => invoice.id === requestedInvoiceId)) return undefined;
    const timer = setTimeout(() => {
      document.getElementById(`invoice-${requestedInvoiceId}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 0);
    return () => clearTimeout(timer);
  }, [invoices, requestedInvoiceId]);

  useEffect(() => {
    if (!paymentId || !searchParams.get("invoice_id")) return undefined;
    let active = true;
    let attempts = 0;
    paymentCheckErrorShown.current = false;
    const timer = window.setInterval(async () => {
      attempts += 1;
      if (attempts > 180) {
        window.clearInterval(timer);
        if (active) toast.error(t("checkout.paymentStatusError"));
        return;
      }
      try {
        const { data } = await api.get(`/payments/${paymentGateway}/${encodeURIComponent(paymentId)}`);
        if (!active) return;
        setPaymentStatus(data.status);
        if (data.status === "Succeeded") {
          window.clearInterval(timer);
          toast.success(t("bill.paidSuccess"));
          await load();
          setSearchParams({ invoice: data.invoice_id }, { replace: true });
        } else if (["Failed", "Expired", "Returned", "PartialReturned"].includes(data.status)) {
          window.clearInterval(timer);
          toast.error(t("checkout.paymentFailed"));
          await load();
          setSearchParams({ invoice: data.invoice_id }, { replace: true });
        }
      } catch (error) {
        if (active && !paymentCheckErrorShown.current) {
          paymentCheckErrorShown.current = true;
          toast.error(formatApiError(error.response?.data?.detail) || t("checkout.paymentStatusError"));
        }
      }
    }, 2000);
    return () => { active = false; window.clearInterval(timer); };
  }, [paymentGateway, paymentId, searchParams, setSearchParams]);

  const frozen = (invoices || []).some((i) => i.effective_status === "overdue");
  const visibleInvoices = (invoices || []).filter((invoice) => filter === "all" || invoice.effective_status === filter);
  const dateLocale = lang === "ka" ? "ka-GE" : lang === "ru" ? "ru-RU" : "en-US";

  const downloadPdf = async (inv) => {
    setDownloading(inv.id);
    try {
      const res = await api.get(`/invoices/${inv.id}/pdf`, { responseType: "blob" });
      const blob = res.data instanceof Blob ? res.data : new Blob([res.data], { type: "application/pdf" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      const safeInvoiceNo = String(inv.invoice_no || inv.id).replace(/[^a-zA-Z0-9._-]+/g, "_");
      link.href = url;
      link.download = `${safeInvoiceNo}.pdf`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (error) {
      let detail = error.response?.data?.detail;
      if (error.response?.data instanceof Blob) {
        try { detail = JSON.parse(await error.response.data.text()).detail || detail; } catch { /* use generic error */ }
      }
      toast.error(formatApiError(detail) || t("bill.pdfError"));
    } finally {
      setDownloading("");
    }
  };

  const payInvoice = async (invoice) => {
    if (!invoice || paying) return;
    setPaying(invoice.id);
    try {
      const { data } = await api.post(`/invoices/${encodeURIComponent(invoice.id)}/pay`, { gateway }, {
        headers: { "Idempotency-Key": crypto.randomUUID() },
      });
      setPaymentTarget(null);
      window.location.assign(data.redirect_url);
    } catch (error) {
      toast.error(formatApiError(error.response?.data?.detail) || t("bill.payError"));
    } finally {
      setPaying("");
    }
  };

  const requestInvoicePayment = (invoice) => setPaymentTarget(invoice);

  if (invoices === null) return (
    <div className="space-y-5" data-testid="supplier-invoices-skeleton" aria-busy="true">
      <Skeleton className="h-12 w-64" />
      <Skeleton className="h-10 w-full" />
      <Skeleton className="h-64 w-full" />
    </div>
  );

  return (
    <div className="space-y-6" data-testid="supplier-invoices-page">
      <div>
        <h1 className="text-2xl font-bold tracking-tight sm:text-3xl">{t("bill.invoicesTitle")}</h1>
        <p className="mt-1 text-sm text-muted-foreground">{t("bill.subtitle")}</p>
      </div>
      {summary && (
        <section className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5" data-testid="supplier-billing-summary" aria-label={summary.period_label}>
          {[
            [t("finance.periodSales"), summary.current_period_sales],
            [t("bill.accrued"), summary.accrued_commission],
            [t("bill.outstanding"), summary.unpaid_invoice_total],
            [t("bill.payableTotal"), summary.payable_total],
            [t("bill.collected"), summary.paid_commission_total],
          ].map(([label, amount]) => (
            <div key={label} className="rounded-lg border border-border bg-card p-3">
              <p className="text-xs text-muted-foreground">{label}</p>
              <p className="mt-1 text-lg font-semibold tabular-nums">{money(amount)}</p>
              {label === t("bill.outstanding") && <p className="mt-1 text-[11px] text-muted-foreground">{summary.unpaid_invoice_count} {t("bill.invoicesCount")}</p>}
            </div>
          ))}
        </section>
      )}
      {paymentId && paymentStatus !== "Succeeded" && (
        <p role="status" className="rounded-lg border border-info/30 bg-info/5 p-3 text-sm text-muted-foreground">{t("bill.paymentPending")}</p>
      )}
      {loadError && <p role="alert" className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">{loadError} <Button size="sm" variant="outline" className="ml-2" onClick={load}>{t("common.retry")}</Button></p>}

      {frozen && (
        <div data-testid="frozen-banner" className="flex items-start gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-sm text-rose-500">
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0" />
          <p className="font-medium">{t("bill.frozenBanner")}</p>
        </div>
      )}

      <div className="flex flex-wrap gap-2" role="group" aria-label={t("bill.filter.all")} data-testid="supplier-invoice-status-filters">
        {["all", "pending", "overdue", "paid"].map((value) => (
          <Button
            key={value} type="button" size="sm" variant={filter === value ? "default" : "outline"}
            aria-pressed={filter === value} onClick={() => setFilter(value)}
            data-testid={`supplier-invoice-filter-${value}`}
          >
            {t(`bill.filter.${value}`)}
          </Button>
        ))}
      </div>

      {visibleInvoices.length === 0 ? (
        <div className="rounded-xl border border-dashed border-border py-16 text-center text-muted-foreground" data-testid="no-invoices">
          <FileText className="mx-auto mb-3 h-10 w-10 opacity-40" />
          {invoices.length === 0 ? t("bill.noInvoices") : t("bill.noInvoicesFiltered")}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-border">
          <table className="w-full text-sm">
            <thead className="bg-secondary/60 text-left text-xs uppercase tracking-wider text-muted-foreground">
              <tr>
                <th className="px-4 py-3">{t("bill.invoiceNo")}</th>
                <th className="px-4 py-3">{t("bill.paymentReference")}</th>
                <th className="px-4 py-3">{t("bill.period")}</th>
                <th className="px-4 py-3">{t("bill.issued")}</th>
                <th className="px-4 py-3">{t("bill.due")}</th>
                <th className="px-4 py-3">{t("bill.paymentHistory")}</th>
                <th className="px-4 py-3 text-right">{t("bill.amount")}</th>
                <th className="px-4 py-3">{t("common.status")}</th>
                <th className="px-4 py-3 text-right">{t("common.actions")}</th>
              </tr>
            </thead>
            <tbody>
              {visibleInvoices.map((inv) => (
                <tr key={inv.id} id={`invoice-${inv.id}`} className="border-t border-border" data-testid={`invoice-row-${inv.invoice_no}`}>
                  <td className="px-4 py-3 font-mono font-semibold">{inv.invoice_no}</td>
                  <td className="px-4 py-3 font-mono text-xs">{inv.payment_reference || "—"}</td>
                  <td className="px-4 py-3">{inv.period_label}</td>
                  <td className="px-4 py-3 text-muted-foreground">{inv.issue_label}</td>
                  <td className="px-4 py-3 text-muted-foreground">{inv.due_label}</td>
                  <td className="px-4 py-3 text-xs text-muted-foreground">
                    {inv.paid_at ? (
                      <>
                        <div>{new Date(inv.paid_at).toLocaleDateString(dateLocale)}</div>
                        <div>{t(`bill.paidVia.${inv.paid_via || "bank_webhook"}`)}{inv.paid_card_last4 ? ` · ••••${inv.paid_card_last4}` : ""}</div>
                      </>
                    ) : "—"}
                  </td>
                  <td className="px-4 py-3 text-right font-semibold">{money(inv.amount)}</td>
                  <td className="px-4 py-3"><StatusBadge status={inv.effective_status} testid={`invoice-status-${inv.invoice_no}`} /></td>
                  <td className="px-4 py-3 text-right">
                    <div className="flex flex-wrap justify-end gap-2">
                      <Button size="sm" variant="outline" onClick={() => downloadPdf(inv)} disabled={downloading === inv.id} data-testid={`download-invoice-${inv.invoice_no}`}>
                        {downloading === inv.id ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="mr-1.5 h-4 w-4" />}
                        {t("bill.download")}
                      </Button>
                      {["pending", "overdue"].includes(inv.effective_status) && (
                        <Button size="sm" onClick={() => requestInvoicePayment(inv)} disabled={!gateway || paying === inv.id} data-testid={`pay-invoice-${inv.invoice_no}`}>
                          {paying === inv.id ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <CreditCard className="mr-1.5 h-4 w-4" />}
                          {t("bill.payNow")}
                        </Button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <Dialog open={!!paymentTarget} onOpenChange={(open) => !open && !paying && setPaymentTarget(null)}>
        <DialogContent className="bg-card sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("bill.confirmPaymentTitle")}</DialogTitle>
            <DialogDescription>{t("bill.confirmPaymentBody").replace("{invoice}", paymentTarget?.invoice_no || "").replace("{amount}", money(paymentTarget?.amount))}</DialogDescription>
          </DialogHeader>
            <div>
              <p className="text-sm font-medium">{t("bill.paymentProvider")}</p>
              <p className="mt-1.5 rounded-md bg-secondary/60 px-3 py-2 text-sm">
                {gateway === "bog" ? "Bank of Georgia" : gateway === "tbc" ? "TBC" : t("bill.noProvider")}
              </p>
              <p className="mt-2 text-xs text-muted-foreground">{t("bill.manualPaymentNote")}</p>
            </div>
          <DialogFooter>
            <Button type="button" variant="outline" disabled={!!paying} onClick={() => setPaymentTarget(null)}>{t("common.cancel")}</Button>
              <Button type="button" disabled={!!paying || !gateway} onClick={() => payInvoice(paymentTarget)}>
              {paying ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <CreditCard className="mr-1.5 h-4 w-4" />}{t("bill.payNow")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
