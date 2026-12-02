import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, formatApiError } from "@/lib/api";
import { useI18n } from "@/context/I18nContext";
import { StatusBadge } from "@/components/StatusBadge";
import { CardForm } from "@/components/CardForm";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FileText, Download, AlertTriangle, CreditCard, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { toast } from "sonner";

const money = (v) => `\u20be${Number(v || 0).toFixed(2)}`;

export default function SupplierInvoices() {
  const { t } = useI18n();
  const [invoices, setInvoices] = useState(null);
  const [filter, setFilter] = useState("all");
  const [downloading, setDownloading] = useState("");
  const [cards, setCards] = useState([]);
  const [cardsLoading, setCardsLoading] = useState(true);
  const [paying, setPaying] = useState("");
  const [paymentTarget, setPaymentTarget] = useState(null);
  const [addCardInvoice, setAddCardInvoice] = useState(null);
  const [loadError, setLoadError] = useState("");
  const [searchParams] = useSearchParams();
  const requestedInvoiceId = searchParams.get("invoice");

  const load = async () => {
    try {
      const { data } = await api.get("/invoices");
      setInvoices(data);
      setLoadError("");
    } catch (error) {
      setInvoices((current) => current || []);
      setLoadError(formatApiError(error.response?.data?.detail) || t("bill.loadError"));
    }
  };
  useEffect(() => { load(); }, []);
  useEffect(() => {
    let active = true;
    api.get("/payments/cards")
      .then(({ data }) => { if (active) setCards(data.cards || []); })
      .catch(() => { if (active) setCards([]); })
      .finally(() => { if (active) setCardsLoading(false); });
    return () => { active = false; };
  }, []);
  useEffect(() => {
    if (!requestedInvoiceId || !invoices?.some((invoice) => invoice.id === requestedInvoiceId)) return undefined;
    const timer = setTimeout(() => {
      document.getElementById(`invoice-${requestedInvoiceId}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 0);
    return () => clearTimeout(timer);
  }, [invoices, requestedInvoiceId]);

  const frozen = (invoices || []).some((i) => i.effective_status === "overdue");
  const visibleInvoices = (invoices || []).filter((invoice) => filter === "all" || invoice.effective_status === filter);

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

  const payInvoice = async (invoice, cardId) => {
    if (!invoice || !cardId || paying) return;
    setPaying(invoice.id);
    try {
      const { data } = await api.post(`/invoices/${encodeURIComponent(invoice.id)}/pay`, { card_id: cardId }, {
        headers: { "Idempotency-Key": crypto.randomUUID() },
      });
      toast.success(t("bill.paidSuccess"));
      setPaymentTarget(null);
      setAddCardInvoice(null);
      setInvoices((current) => (current || []).map((item) => item.id === invoice.id
        ? { ...item, ...data.invoice, effective_status: "paid" }
        : item));
      await load();
    } catch (error) {
      toast.error(formatApiError(error.response?.data?.detail) || t("bill.payError"));
    } finally {
      setPaying("");
    }
  };

  const requestInvoicePayment = (invoice) => {
    if (cards.length) setPaymentTarget({ invoice, card: cards[0] });
    else setAddCardInvoice(invoice);
  };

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
      {loadError && <p role="alert" className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">{loadError} <Button size="sm" variant="outline" className="ml-2" onClick={load}>{t("common.retry")}</Button></p>}

      {frozen && (
        <div data-testid="frozen-banner" className="flex items-start gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-sm text-rose-500">
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0" />
          <p className="font-medium">{t("bill.frozenBanner")}</p>
        </div>
      )}

      <CardForm note={t("card.autoDebitNote")} />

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
                  <td className="px-4 py-3 text-right font-semibold">{money(inv.amount)}</td>
                  <td className="px-4 py-3"><StatusBadge status={inv.effective_status} testid={`invoice-status-${inv.invoice_no}`} /></td>
                  <td className="px-4 py-3 text-right">
                    <div className="flex flex-wrap justify-end gap-2">
                      <Button size="sm" variant="outline" onClick={() => downloadPdf(inv)} disabled={downloading === inv.id} data-testid={`download-invoice-${inv.invoice_no}`}>
                        {downloading === inv.id ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="mr-1.5 h-4 w-4" />}
                        {t("bill.download")}
                      </Button>
                      {["pending", "overdue"].includes(inv.effective_status) && (
                        <Button size="sm" onClick={() => requestInvoicePayment(inv)} disabled={cardsLoading || paying === inv.id} data-testid={`pay-invoice-${inv.invoice_no}`}>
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
            <DialogDescription>{t("bill.confirmPaymentBody").replace("{invoice}", paymentTarget?.invoice.invoice_no || "").replace("{amount}", money(paymentTarget?.invoice.amount))}</DialogDescription>
          </DialogHeader>
          {paymentTarget?.card && <p className="rounded-md bg-secondary/60 px-3 py-2 text-sm">{(paymentTarget.card.brand || "card").toUpperCase()} ••••{paymentTarget.card.last4}</p>}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={!!paying} onClick={() => setPaymentTarget(null)}>{t("common.cancel")}</Button>
            <Button type="button" disabled={!!paying} onClick={() => payInvoice(paymentTarget?.invoice, paymentTarget?.card?.id)}>
              {paying ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <CreditCard className="mr-1.5 h-4 w-4" />}{t("bill.payNow")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!addCardInvoice} onOpenChange={(open) => !open && !paying && setAddCardInvoice(null)}>
        <DialogContent className="bg-card sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("bill.addCardForPayment")}</DialogTitle>
            <DialogDescription>{t("bill.addCardForPaymentBody").replace("{invoice}", addCardInvoice?.invoice_no || "")}</DialogDescription>
          </DialogHeader>
          <CardForm note={t("card.sandboxNote")} onCardSaved={(card) => {
            setCards((current) => [...current.filter((item) => item.id !== card.id), card]);
            const invoice = addCardInvoice;
            setAddCardInvoice(null);
            if (invoice) void payInvoice(invoice, card.id);
          }} />
        </DialogContent>
      </Dialog>
    </div>
  );
}
