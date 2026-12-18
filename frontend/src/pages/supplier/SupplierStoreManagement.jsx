import { useCallback, useEffect, useState } from "react";
import { api, formatApiError } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ArrowLeft, Ban, CheckCircle2, Clock3, Loader2, Mail, MapPin, Phone, RefreshCw, Save, Tags } from "lucide-react";
import { toast } from "sonner";
import { useI18n } from "@/context/I18nContext";
import { creditTermsForm, parseCreditTerms } from "@/lib/creditTerms.mjs";

const money = (value) => `₾${Number(value || 0).toFixed(2)}`;

function dateTime(value) {
  return value ? new Date(value).toLocaleString("ka-GE") : "—";
}

function smsMessage(status) {
  if (status === "sent") return "SMS შეტყობინება გაიგზავნა.";
  if (status === "not_configured") return "სტატუსი განახლდა, თუმცა SMS პროვაიდერი კონფიგურირებული არ არის.";
  if (status === "missing_phone") return "სტატუსი განახლდა, თუმცა მაღაზიის ტელეფონის ნომერი მითითებული არ არის.";
  return "სტატუსი განახლდა, მაგრამ SMS ვერ გაიგზავნა. სცადეთ ხელახლა ან შეამოწმეთ SMS პროვაიდერი.";
}

export default function SupplierStoreManagement({ connection, onBack, onManagePricing, refreshToken = 0, onChanged }) {
  const { t } = useI18n();
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [terms, setTerms] = useState({
    consignment_enabled: false, credit_limit: "", payment_due_days: "",
  });
  const [savingTerms, setSavingTerms] = useState(false);
  const [freezeOpen, setFreezeOpen] = useState(false);
  const [reasonCode, setReasonCode] = useState("overdue");
  const [reason, setReason] = useState("");
  const [savingStatus, setSavingStatus] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data: result } = await api.get(`/supplier/stores/${encodeURIComponent(connection.store_id)}/management`);
      setData(result);
      setTerms({
        consignment_enabled: result.credit.consignment_enabled === true,
        ...creditTermsForm(result.credit),
      });
      setError("");
    } catch (requestError) {
      setError(formatApiError(requestError.response?.data?.detail));
    } finally {
      setLoading(false);
    }
  }, [connection.store_id]);

  useEffect(() => { load(); }, [load, refreshToken]);

  const saveTerms = async (event) => {
    event.preventDefault();
    let creditTerms;
    try {
      creditTerms = parseCreditTerms(terms);
    } catch (error) {
      if (!(error instanceof RangeError)) throw error;
      toast.error(t("finance.invalidCreditTerms"));
      return;
    }
    setSavingTerms(true);
    try {
      await api.put(`/supplier/stores/${encodeURIComponent(connection.store_id)}/credit`, {
        consignment_enabled: terms.consignment_enabled,
        ...creditTerms,
      });
      toast.success(t("finance.termsSaved"));
      await load();
      onChanged?.();
    } catch (requestError) {
      toast.error(formatApiError(requestError.response?.data?.detail));
    } finally {
      setSavingTerms(false);
    }
  };

  const freeze = async (event) => {
    event.preventDefault();
    if (reason.trim().length < 3) {
      toast.error("გაყინვის მიზეზი აუცილებელია (მინიმუმ 3 სიმბოლო).");
      return;
    }
    setSavingStatus(true);
    try {
      const { data: result } = await api.post(`/supplier/stores/${encodeURIComponent(connection.store_id)}/freeze`, {
        reason_code: reasonCode,
        reason: reason.trim(),
      });
      toast.message(smsMessage(result.sms?.status));
      setFreezeOpen(false);
      setReason("");
      await load();
      onChanged?.();
    } catch (requestError) {
      toast.error(formatApiError(requestError.response?.data?.detail));
    } finally {
      setSavingStatus(false);
    }
  };

  const activate = async () => {
    setSavingStatus(true);
    try {
      const { data: result } = await api.post(`/supplier/stores/${encodeURIComponent(connection.store_id)}/activate`);
      toast.message(smsMessage(result.sms?.status));
      await load();
      onChanged?.();
    } catch (requestError) {
      toast.error(formatApiError(requestError.response?.data?.detail));
    } finally {
      setSavingStatus(false);
    }
  };

  const storeName = data?.store?.business_name || data?.store?.name || connection.store_id;
  const frozen = Boolean(data?.connection?.order_blocked);
  const overdue = Number(data?.credit?.overdue_balance || 0);
  const smsStatusLabel = {
    sent: "გაიგზავნა",
    not_configured: "პროვაიდერი არ არის კონფიგურირებული",
    missing_phone: "ტელეფონის ნომერი არ არის მითითებული",
    failed: "გაგზავნა ვერ მოხერხდა",
  };

  return (
    <section className="space-y-5" data-testid="supplier-store-management">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2">
          <Button type="button" variant="ghost" onClick={onBack} aria-label="უკან მაღაზიების სიაში"><ArrowLeft className="h-4 w-4" /></Button>
          <div className="min-w-0">
            <h2 className="truncate text-lg font-semibold">{storeName}</h2>
            <p className="truncate text-xs text-muted-foreground">{data?.store?.city || "—"}</p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge className={frozen ? "border-rose-500/30 bg-rose-500/10 text-rose-500" : "border-emerald-500/30 bg-emerald-500/10 text-emerald-500"}>
            {frozen ? "გაყინული" : "აქტიური"}
          </Badge>
          <Button type="button" variant="outline" size="sm" disabled={loading} onClick={load} aria-label="განახლება"><RefreshCw className="mr-1.5 h-4 w-4" />განახლება</Button>
        </div>
      </header>
      {data && <dl className="grid min-w-0 gap-3 border-b border-border pb-4 sm:grid-cols-2 xl:grid-cols-3" data-testid="store-contact-details">
        <div className="flex min-w-0 items-start gap-2"><Phone className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" /><div className="min-w-0"><dt className="text-[11px] font-medium text-muted-foreground">ტელეფონი</dt><dd className="break-words text-sm">{data.store.phone || "მითითებული არ არის"}</dd></div></div>
        <div className="flex min-w-0 items-start gap-2"><Mail className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" /><div className="min-w-0"><dt className="text-[11px] font-medium text-muted-foreground">ელფოსტა</dt><dd className="break-words text-sm">{data.store.email || "მითითებული არ არის"}</dd></div></div>
        <div className="flex min-w-0 items-start gap-2 sm:col-span-2 xl:col-span-1"><MapPin className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" /><div className="min-w-0"><dt className="text-[11px] font-medium text-muted-foreground">მისამართი</dt><dd className="break-words text-sm">{data.store.address || "მითითებული არ არის"}</dd></div></div>
      </dl>}
      {data?.connection?.last_status_sms_status && <p className="text-xs text-muted-foreground" role="status">ბოლო SMS: {smsStatusLabel[data.connection.last_status_sms_status] || data.connection.last_status_sms_status} · {dateTime(data.connection.last_status_sms_at)}</p>}

      {loading && !data ? <p className="py-10 text-center text-sm text-muted-foreground" role="status">მაღაზიის მონაცემები იტვირთება...</p>
        : error && !data ? <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-4 text-sm" role="alert">{error}<Button type="button" variant="outline" size="sm" className="ml-3" onClick={load}>ხელახლა ცდა</Button></div>
          : data && <>
            {frozen && (
              <div className="flex flex-col gap-2 rounded-lg border border-rose-500/30 bg-rose-500/5 p-4 text-sm sm:flex-row sm:items-start sm:justify-between">
                <div>
                  <p className="font-semibold text-rose-500">შეკვეთები გაყინულია</p>
                  <p className="mt-1 text-muted-foreground">მიზეზი: {data.connection.order_blocked_reason || data.connection.last_order_block_reason || "—"}</p>
                  {Number(data.connection.order_blocked_debt_amount || 0) > 0 && <p className="mt-1 text-muted-foreground">გაყინვისას დასაფარი დავალიანება: {money(data.connection.order_blocked_debt_amount)}</p>}
                  <p className="mt-1 text-xs text-muted-foreground">გაყინულია: {dateTime(data.connection.order_blocked_at)}</p>
                </div>
                <Button type="button" size="sm" disabled={savingStatus || overdue > 0} onClick={activate} data-testid="activate-store">
                  {savingStatus ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <CheckCircle2 className="mr-1.5 h-4 w-4" />}
                  ხელახლა გააქტიურება
                </Button>
              </div>
            )}
            {frozen && overdue > 0 && <p className="text-xs text-rose-500" role="status">ხელახლა გააქტიურებამდე დაფარეთ ვადაგადაცილებული დავალიანება: {money(overdue)}.</p>}
            {error && <p className="text-xs text-amber-500" role="status">მონაცემების განახლება ვერ მოხერხდა; ნაჩვენებია ბოლო წარმატებით ჩატვირთული ინფორმაცია.</p>}

            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              <Metric label="სავაჭრო ბრუნვა" value={money(data.statistics.turnover)} />
              <Metric label="შეკვეთები" value={data.statistics.order_count} detail={`${data.statistics.delivered_order_count} მიწოდებული`} />
              <Metric label="აქტიური შეკვეთები" value={data.statistics.active_order_count} />
              <Metric label="ბოლო შეკვეთა" value={dateTime(data.statistics.last_order_at)} compact />
            </div>

            <div className="grid gap-4 xl:grid-cols-2">
              <section className="space-y-4 rounded-lg border border-border bg-card p-4" aria-label="მაღაზიის პირობები">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <h3 className="font-semibold">დავალიანება და პირობები</h3>
                    <p className="mt-1 text-xs text-muted-foreground">დაკავშირებულია: {dateTime(data.connection.created_at)}</p>
                  </div>
                  <Button type="button" variant="outline" size="sm" onClick={onManagePricing}><Tags className="mr-1.5 h-4 w-4" />ინდივიდუალური ფასები</Button>
                </div>
                <div className="grid grid-cols-2 gap-3 text-sm">
                  <div className="rounded-md bg-secondary/40 p-3"><p className="text-xs text-muted-foreground">მიმდინარე დავალიანება</p><p className="mt-1 font-mono font-semibold">{money(data.credit.outstanding_balance)}</p></div>
                  <div className={`rounded-md p-3 ${overdue > 0 ? "bg-rose-500/10" : "bg-secondary/40"}`}><p className="text-xs text-muted-foreground">ვადაგადაცილებული</p><p className={`mt-1 font-mono font-semibold ${overdue > 0 ? "text-rose-500" : ""}`}>{money(overdue)}</p></div>
                  <div className="rounded-md bg-secondary/40 p-3"><p className="text-xs text-muted-foreground">{t("finance.creditLimit")}</p><p className="mt-1 font-mono font-semibold">{data.credit.credit_limit == null ? t("finance.unlimited") : money(data.credit.credit_limit)}</p></div>
                  <div className="rounded-md bg-secondary/40 p-3"><p className="text-xs text-muted-foreground">{t("finance.availableCredit")}</p><p className="mt-1 font-mono font-semibold">{data.credit.available_credit == null ? t("finance.unlimited") : money(data.credit.available_credit)}</p></div>
                </div>
                {data.credit.due_orders.length > 0 && <ul className="space-y-1 text-xs text-muted-foreground">{data.credit.due_orders.slice(0, 5).map((order) => <li key={order.id} className="flex flex-wrap justify-between gap-2"><span>{order.order_no} · ვადა {dateTime(order.payment_due_date)}</span><span className={order.overdue ? "text-rose-500" : ""}>{money(order.balance_due)} · {order.payment_status}</span></li>)}</ul>}
                <form onSubmit={saveTerms} className="grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
                  <label className="col-span-full flex items-center gap-2 text-sm text-foreground">
                    <input type="checkbox" checked={terms.consignment_enabled}
                      onChange={(event) => setTerms((current) => ({ ...current, consignment_enabled: event.target.checked }))}
                      data-testid="store-consignment-enabled" />
                    {t("finance.enableForStore")}
                  </label>
                  <label className="space-y-1 text-xs text-muted-foreground">{t("finance.creditLimit")} (₾, {t("finance.emptyUnlimited")})<Input type="number" min="0" max="100000000" step="0.01" value={terms.credit_limit} onChange={(event) => setTerms((current) => ({ ...current, credit_limit: event.target.value }))} data-testid="store-credit-limit" /></label>
                  <label className="space-y-1 text-xs text-muted-foreground">{t("finance.paymentTerms")} ({t("finance.emptyNoDeadline")})<Input type="number" min="1" max="365" step="1" value={terms.payment_due_days} onChange={(event) => setTerms((current) => ({ ...current, payment_due_days: event.target.value }))} data-testid="store-payment-due-days" /></label>
                  <Button type="submit" disabled={savingTerms}><Save className="mr-1.5 h-4 w-4" />{t("common.save")}</Button>
                </form>
              </section>

              <section className="space-y-3 rounded-lg border border-border bg-card p-4" aria-label="შეკვეთების ისტორია">
                <h3 className="font-semibold">ბოლო შეკვეთები</h3>
                {data.recent_orders.length ? <ul className="divide-y divide-border">{data.recent_orders.map((order) => <li key={order.id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm"><span className="min-w-0"><span className="font-mono font-medium">{order.order_no || order.id}</span><span className="ml-2 text-xs text-muted-foreground">{dateTime(order.created_at)}</span></span><span className="flex items-center gap-2"><Badge variant="outline">{order.status}</Badge><span className="font-mono">{money(order.total)}</span></span></li>)}</ul> : <p className="py-6 text-center text-sm text-muted-foreground">შეკვეთების ისტორია ჯერ არ არის.</p>}
                {data.connection.order_block_history?.length > 0 && <details className="rounded-md border border-border px-3 py-2"><summary className="cursor-pointer text-xs font-medium">გაყინვის / აქტივაციის ისტორია</summary><ul className="mt-2 space-y-2">{[...data.connection.order_block_history].reverse().map((event, index) => <li key={`${event.at}-${index}`} className="flex flex-wrap justify-between gap-2 text-xs text-muted-foreground"><span>{event.action === "frozen" ? `გაყინვა: ${event.reason || "—"}` : "ხელახლა გააქტიურდა"}</span><time>{dateTime(event.at)}</time></li>)}</ul></details>}
                <p className="flex items-center gap-1.5 text-[11px] text-muted-foreground"><Clock3 className="h-3.5 w-3.5" />აქტიურობა: {data.statistics.first_order_at ? `პირველი შეკვეთა ${dateTime(data.statistics.first_order_at)}` : "შეკვეთა ჯერ არ ყოფილა"}</p>
              </section>
            </div>

            {!frozen && <div className="flex justify-end"><Button type="button" variant="outline" className="text-rose-500" onClick={() => setFreezeOpen(true)} data-testid="freeze-store"><Ban className="mr-1.5 h-4 w-4" />გაყინვა / დეაქტივაცია</Button></div>}
          </>}

      <Dialog open={freezeOpen} onOpenChange={(open) => !savingStatus && setFreezeOpen(open)}>
        <DialogContent className="bg-card sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>მაღაზიის შეკვეთების გაყინვა</DialogTitle>
            <DialogDescription>მაღაზიისთვის დაიბლოკება ამ დისტრიბუტორისგან ახალი შეკვეთები. მიზეზი ჩაიწერება ისტორიაში და გაეგზავნება შეტყობინება.</DialogDescription>
          </DialogHeader>
          <form onSubmit={freeze} className="space-y-4">
            <label className="block space-y-1 text-sm">მიზეზის ტიპი<select value={reasonCode} onChange={(event) => setReasonCode(event.target.value)} className="h-10 w-full rounded-md border border-input bg-background px-3"><option value="debt">დავალიანება</option><option value="overdue">ვადის გადაცილება</option><option value="other">სხვა მიზეზი</option></select></label>
            <label className="block space-y-1 text-sm">დეტალური მიზეზი<textarea value={reason} onChange={(event) => setReason(event.target.value)} maxLength={500} minLength={3} required rows={3} className="w-full rounded-md border border-input bg-background px-3 py-2 text-sm" data-testid="freeze-reason" /></label>
            <DialogFooter>
              <Button type="button" variant="outline" disabled={savingStatus} onClick={() => setFreezeOpen(false)}>გაუქმება</Button>
              <Button type="submit" variant="destructive" disabled={savingStatus}>{savingStatus && <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />}გაყინვა</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </section>
  );
}

function Metric({ label, value, detail, compact = false }) {
  return <div className="min-w-0 rounded-lg border border-border bg-card p-4"><p className="text-xs text-muted-foreground">{label}</p><p className={`mt-1 break-words font-bold ${compact ? "text-sm" : "text-2xl"}`}>{value}</p>{detail && <p className="mt-1 text-xs text-muted-foreground">{detail}</p>}</div>;
}