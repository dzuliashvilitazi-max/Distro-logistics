import { useEffect, useState } from "react";
import { api, formatApiError } from "@/lib/api";
import { useI18n } from "@/context/I18nContext";
import { Plus, Save, Percent, Tags, Building2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { toast } from "sonner";

export default function AdminSettings() {
  const { t } = useI18n();
  const [s, setS] = useState(null);
  const [cats, setCats] = useState([]);
  const [newCat, setNewCat] = useState("");

  useEffect(() => {
    api.get("/admin/settings").then((r) => setS(r.data));
    api.get("/categories").then((r) => setCats(r.data));
  }, []);

  const saveRate = async () => {
    const feeValue = Number(s.fee_value);
    if (!Number.isFinite(feeValue) || feeValue < 0 || feeValue > 100) {
      toast.error(t("adm.feeRateInvalid"));
      return;
    }
    try {
      const { data } = await api.put("/admin/settings", { fee_type: "percent", fee_value: feeValue, fee_payer: "supplier" });
      setS(data);
      toast.success(t("adm.feeSaved"));
    } catch (e) { toast.error(formatApiError(e.response?.data?.detail)); }
  };

  const saveIssuer = async () => {
    try { const { data } = await api.put("/admin/settings", { issuer_name: s.issuer_name || "", issuer_tax_id: s.issuer_tax_id || "", issuer_iban: s.issuer_iban || "", payment_provider: s.payment_provider || "tbc", payment_client_id: s.payment_client_id || "", payment_secret: s.payment_secret || "" }); setS(data); toast.success(t("bill.issuerSaved")); }
    catch (e) { toast.error(formatApiError(e.response?.data?.detail)); }
  };
  const addCat = async () => {
    if (!newCat.trim()) return;
    try { const { data } = await api.post("/categories", { name: newCat.trim() }); setCats(data); setNewCat(""); toast.success(t("cat.added")); }
    catch (e) { toast.error(formatApiError(e.response?.data?.detail)); }
  };

  if (!s) return <div className="h-64 animate-pulse rounded-xl bg-secondary" />;

  return (
    <div className="max-w-2xl space-y-6">
      <h1 className="text-2xl font-bold tracking-tight sm:text-3xl">{t("nav.settings")}</h1>

      <div className="rounded-xl border border-border bg-card p-6">
        <h3 className="flex items-center gap-2 text-lg font-semibold"><Percent className="h-5 w-5 text-primary" /> {t("adm.feeSettings")}</h3>
        <div className="mt-4 space-y-4">
          <div>
            <Label htmlFor="fee-rate">{t("adm.feePercent")}</Label>
            <div className="mt-1.5 flex items-center gap-2">
              <Input id="fee-rate" type="number" min="0" max="100" step="0.01" value={s.fee_value ?? 3} onChange={(event) => setS({ ...s, fee_value: event.target.value })} data-testid="fee-value" />
              <span className="text-sm font-semibold">%</span>
            </div>
          </div>
          <p className="mt-2 text-sm text-muted-foreground">{t("adm.feeDistributorOnly")}</p>
          {s.fee_rate_source === "default" && <p className="text-xs text-muted-foreground">{t("adm.feeRateDefault")}</p>}
          <Button onClick={saveRate} data-testid="save-fee-btn"><Save className="mr-1.5 h-4 w-4" /> {t("adm.saveFee")}</Button>
          {!!s.fee_history?.length && (
            <div className="border-t border-border pt-3" data-testid="commission-rate-history">
              <h4 className="mb-2 text-sm font-semibold">{t("adm.feeHistory")}</h4>
              <ul className="space-y-1 text-xs text-muted-foreground">
                {[...s.fee_history].reverse().map((entry, index) => (
                  <li key={`${entry.changed_at}-${index}`} className="flex flex-wrap justify-between gap-x-3 gap-y-1">
                    <span>{entry.previous_rate}% → {entry.rate}% · {entry.changed_by_name || entry.changed_by}</span>
                    <time dateTime={entry.changed_at}>{new Date(entry.changed_at).toLocaleString()}</time>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </div>

      <div className="rounded-xl border border-border bg-card p-6">
        <h3 className="flex items-center gap-2 text-lg font-semibold"><Building2 className="h-5 w-5 text-primary" /> {t("bill.issuerSettings")}</h3>
        {!s.issuer_confirmed && <p role="status" className="mt-3 text-sm text-amber-600">{t("bill.issuerConfirmationRequired")}</p>}
        <div className="mt-4 space-y-4">
          <div><Label htmlFor="iname">{t("bill.issuerName")}</Label><Input id="iname" value={s.issuer_name || ""} onChange={(e) => setS({ ...s, issuer_name: e.target.value })} className="mt-1.5" data-testid="issuer-name" /></div>
          <div><Label htmlFor="itax">{t("bill.issuerTaxId")}</Label><Input id="itax" value={s.issuer_tax_id || ""} onChange={(e) => setS({ ...s, issuer_tax_id: e.target.value })} className="mt-1.5" data-testid="issuer-tax-id" /></div>
          <div><Label htmlFor="iiban">{t("bill.issuerIban")}</Label><Input id="iiban" value={s.issuer_iban || ""} onChange={(e) => setS({ ...s, issuer_iban: e.target.value })} className="mt-1.5" data-testid="issuer-iban" /></div>
          <div>
            <Label htmlFor="pprov">{t("pay.provider")}</Label>
            <select id="pprov" value={s.payment_provider || "tbc"} onChange={(e) => setS({ ...s, payment_provider: e.target.value })} data-testid="payment-provider"
              className="mt-1.5 h-9 w-full rounded-md border border-input bg-transparent px-3 text-sm">
              <option value="tbc">TBC</option><option value="bog">BOG</option><option value="stripe">Stripe</option>
            </select>
          </div>
          <div><Label htmlFor="pcid">{t("pay.clientId")}</Label><Input id="pcid" value={s.payment_client_id || ""} onChange={(e) => setS({ ...s, payment_client_id: e.target.value })} className="mt-1.5" autoComplete="off" data-testid="payment-client-id" /></div>
          <div><Label htmlFor="psec">{t("pay.secret")}</Label><Input id="psec" type="password" value={s.payment_secret || ""} onChange={(e) => setS({ ...s, payment_secret: e.target.value })} placeholder={s.payment_secret_set ? t("pay.secretKeep") : ""} className="mt-1.5" autoComplete="new-password" data-testid="payment-secret" /></div>
          <Button onClick={saveIssuer} data-testid="save-issuer-btn"><Save className="mr-1.5 h-4 w-4" /> {t("bill.saveIssuer")}</Button>
        </div>
      </div>

      <div className="rounded-xl border border-border bg-card p-6">
        <h3 className="flex items-center gap-2 text-lg font-semibold"><Tags className="h-5 w-5 text-primary" /> {t("cat.manage")}</h3>
        <div className="mt-4 flex flex-wrap gap-2">
          {cats.map((c, index) => <Badge key={`${c}-${index}`} className="bg-secondary text-secondary-foreground" data-testid={`category-chip-${c}`}>{c}</Badge>)}
        </div>
        <div className="mt-4 flex gap-2">
          <Input value={newCat} onChange={(e) => setNewCat(e.target.value)} placeholder={t("cat.addNew")} data-testid="new-category-input" onKeyDown={(e) => e.key === "Enter" && addCat()} />
          <Button onClick={addCat} data-testid="add-category-btn"><Plus className="mr-1.5 h-4 w-4" /> {t("cat.addNew")}</Button>
        </div>
      </div>
    </div>
  );
}
