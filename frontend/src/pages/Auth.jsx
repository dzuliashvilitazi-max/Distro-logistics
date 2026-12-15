import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useAuth } from "@/context/AuthContext";
import { useI18n } from "@/context/I18nContext";
import { api, requestErrorMessage } from "@/lib/api";
import { PublicLangSwitcher } from "@/pages/Landing";
import { Truck, Store, Warehouse, Loader2, ArrowRight, Mail } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { toast } from "sonner";
import { BusinessSectorCheckboxes } from "@/components/BusinessSectorCheckboxes";
import { ESTABLISHMENT_TYPES } from "@/lib/businessEntity";
import { CityMultiSelect } from "@/components/CityMultiSelect";
import { GEORGIAN_BANKS, validateGeorgianIban } from "@/lib/banks";
import { GeorgianIbanField } from "@/components/GeorgianIbanField";
import { cn } from "@/lib/utils";

export default function Auth({ mode }) {
  const isRegister = mode === "register";
  const { login, register, verifyOtp, resendOtp, completeStaffPasswordReset } = useAuth();
  const { t } = useI18n();
  const navigate = useNavigate();
  const [loading, setLoading] = useState(false);
  const [role, setRole] = useState("retailer");
  const [agreed, setAgreed] = useState(false);
  const [agreedDistributor, setAgreedDistributor] = useState(false);
  const [verifyEmail, setVerifyEmail] = useState(null);
  const [verificationEmailSent, setVerificationEmailSent] = useState(true);
  const [code, setCode] = useState("");
  const [verifying, setVerifying] = useState(false);
  const [mustChangePassword, setMustChangePassword] = useState(false);
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [accountNotifications, setAccountNotifications] = useState(null);
  const [form, setForm] = useState({ email: "", password: "", name: "", business_name: "", address: "", city: "", cities: [], phone: "", category: "", category_ids: [], business_sectors: [], identification_number: "", vat_registered: null, establishment_type: "grocery", establishment_type_other: "", bank_name: "", iban: "" });

  const set = (k) => (e) => {
    if (k === "email" || k === "password") setAccountNotifications(null);
    setForm((f) => ({ ...f, [k]: e.target.value }));
  };

  const submit = async (e) => {
    e.preventDefault();
    if (isRegister && !agreed) { toast.error(t("auth.mustAgree")); return; }
    if (isRegister && role === "supplier" && !agreedDistributor) { toast.error(t("auth.mustAgreeDistributor")); return; }
    if (isRegister && form.vat_registered === null) { toast.error(t("vat.required")); return; }
    if (isRegister) {
      const ibanStatus = validateGeorgianIban(form.iban).status;
      if (ibanStatus !== "valid") {
        toast.error(t(ibanStatus === "empty" ? "iban.required" : ibanStatus === "format" ? "iban.format" : "iban.invalid"));
        if (ibanStatus !== "empty") toast.message(t("iban.retry"));
        return;
      }
    }
    setLoading(true);
    try {
      if (isRegister) {
        const res = await register({ ...form, role, accept_terms: true, accept_distributor_agreement: role === "supplier" && agreedDistributor });
        if (res.verification_required) {
          setVerifyEmail(res.email);
          setVerificationEmailSent(res.email_sent !== false);
          if (res.email_sent === false) toast.error(t("verify.deliveryFailed"));
          else toast.success(`${t("verify.sentTo")} ${res.email}`);
        } else {
          toast.success(role === "supplier" ? t("auth.supplierCreated") : t("auth.welcomeMsg"));
          navigate("/");
        }
      } else {
        let user;
        if (mustChangePassword) {
          if (newPassword !== confirmPassword) {
            toast.error(t("auth.passwordMismatch"));
            setLoading(false);
            return;
          }
          user = await completeStaffPasswordReset(form.email, form.password, newPassword);
        } else {
          user = await login(form.email, form.password);
        }
        toast.success(`${t("auth.welcomeBack")}, ${user?.business_name}`);
        navigate("/");
      }
    } catch (err) {
      const detail = err.response?.data?.detail;
      if (detail === "EMAIL_NOT_VERIFIED") {
        setVerifyEmail(form.email);
        setVerificationEmailSent(true);
        toast.message(t("verify.notVerified"));
      } else if (detail === "ACCOUNT_APPROVAL_PENDING") {
        toast.error("თქვენი ანგარიში ჯერ არ არის დამტკიცებული ადმინისტრატორის მიერ.");
      } else if (detail?.code === "ACCOUNT_REJECTED") {
        toast.error(detail.reason ? `ანგარიში უარყოფილია: ${detail.reason}` : "ანგარიში უარყოფილია.");
      } else if (detail?.code === "PASSWORD_RESET_REQUIRED") {
        setMustChangePassword(true);
        setNewPassword("");
        setConfirmPassword("");
      } else {
        toast.error(requestErrorMessage(err));
      }
    } finally {
      setLoading(false);
    }
  };

  const doVerify = async (e) => {
    e.preventDefault();
    setVerifying(true);
    try {
      const verifiedUser = await verifyOtp(verifyEmail, code);
      if (verifiedUser?.approval_pending) {
        toast.success(verifiedUser.approval_message);
        setVerifyEmail(null);
      } else {
        toast.success(t("verify.success"));
        navigate("/");
      }
    } catch (err) {
      toast.error(requestErrorMessage(err));
    } finally {
      setVerifying(false);
    }
  };

  const doResend = async () => {
    try { await resendOtp(verifyEmail); setVerificationEmailSent(true); toast.success(t("verify.resent")); }
    catch (err) { toast.error(requestErrorMessage(err)); }
  };

  const viewAccountNotifications = async () => {
    setLoading(true);
    try {
      const { data } = await api.post("/auth/account-notifications", {
        email: form.email, password: form.password,
      });
      setAccountNotifications(data);
    } catch (err) {
      setAccountNotifications(null);
      toast.error(requestErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  if (verifyEmail) {
    return (
      <div className="grid min-h-screen place-items-center bg-background p-6">
        <div className="w-full max-w-md text-center" data-testid="verify-screen">
          <div className="mx-auto mb-5 flex h-16 w-16 items-center justify-center rounded-2xl bg-primary/15"><Mail className="h-8 w-8 text-primary" /></div>
          <h1 className="text-2xl font-extrabold tracking-tight">{t("verify.title")}</h1>
          <p className="mt-2 text-sm text-muted-foreground">{verificationEmailSent ? <>{t("verify.sentTo")} <span className="font-semibold text-foreground" data-testid="verify-email">{verifyEmail}</span>. {t("verify.instruction")}</> : t("verify.deliveryFailed")}</p>
          <form onSubmit={doVerify} className="mt-6 space-y-4">
            <Input value={code} onChange={(e) => setCode(e.target.value.replace(/\D/g, "").slice(0, 6))} inputMode="numeric" maxLength={6} placeholder="------" className="h-14 text-center text-2xl font-bold tracking-[0.5em]" data-testid="verify-code-input" />
            <Button type="submit" className="h-11 w-full text-base" disabled={verifying || code.length !== 6} data-testid="verify-submit">
              {verifying ? <Loader2 className="h-5 w-5 animate-spin" /> : <>{t("verify.verifyBtn")} <ArrowRight className="ml-1.5 h-4 w-4" /></>}
            </Button>
          </form>
          <button onClick={doResend} className="mt-4 text-sm font-semibold text-primary hover:underline" data-testid="verify-resend">{t("verify.resend")}</button>
          <button onClick={() => { setVerifyEmail(null); setCode(""); }} className="mt-6 block w-full text-xs text-muted-foreground hover:underline" data-testid="verify-back">← {t("auth.signIn")}</button>
        </div>
      </div>
    );
  }

  return (
    <div className="grid min-h-screen lg:grid-cols-2">
      <div className="relative hidden flex-col justify-between overflow-hidden bg-primary p-12 text-primary-foreground lg:flex">
        <img src="https://images.unsplash.com/photo-1587293852726-70cdb56c2866?crop=entropy&cs=srgb&fm=jpg&q=85&w=1000" alt="Warehouse" className="absolute inset-0 h-full w-full object-cover opacity-20" />
        <Link to="/" className="relative flex items-center gap-2.5">
          <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-white/15 backdrop-blur"><Truck className="h-5 w-5" /></div>
          <p className="text-xl font-extrabold">Distro<span className="opacity-80">Logistics</span></p>
        </Link>
        <div className="relative">
          <h2 className="text-3xl font-bold leading-tight">{t("auth.sidebarTitle")}</h2>
          <p className="mt-4 max-w-sm text-primary-foreground/80">{t("auth.sidebarSubtitle")}</p>
        </div>
        <p className="relative font-mono text-xs uppercase tracking-wider text-primary-foreground/70">© 2026 Distro Logistics</p>
      </div>

      <div className="flex items-center justify-center p-6 sm:p-12">
        <div className="w-full max-w-md">
          <div className="mb-4 flex justify-end"><PublicLangSwitcher /></div>
          <h1 className="text-3xl font-extrabold tracking-tight">{isRegister ? t("auth.createYourAccount") : t("auth.signIn")}</h1>
          <p className="mt-2 text-sm text-muted-foreground">{mustChangePassword ? t("auth.temporaryPasswordInstruction") : isRegister ? t("auth.registerSubtitle") : t("auth.signInSubtitle")}</p>
          {!isRegister && accountNotifications && (
            <section className="mt-4 rounded-lg border p-4" aria-label="ანგარიშის შეტყობინებები">
              <h2 className="font-semibold">ანგარიშის შეტყობინებები</h2>
              {accountNotifications.notifications.length === 0 && <p className="mt-2 text-sm">შეტყობინებები არ არის.</p>}
              {accountNotifications.notifications.map((item) => (
                <p className="mt-2 text-sm" key={item.id}>{item.text} <span className="text-muted-foreground">{item.created_at}</span></p>
              ))}
              {accountNotifications.total > accountNotifications.notifications.length && <p className="mt-2 text-sm">ნაჩვენებია ბოლო 50 შეტყობინება.</p>}
            </section>
          )}

          <form onSubmit={submit} className="mt-8 space-y-4">
            {isRegister && (
              <div className="grid grid-cols-2 gap-3">
                {[{ v: "retailer", i: Store }, { v: "supplier", i: Warehouse }].map((r) => (
                  <button type="button" key={r.v} onClick={() => setRole(r.v)} data-testid={`role-select-${r.v}`}
                    className={cn("flex flex-col items-center gap-2 rounded-xl border-2 p-4 transition-colors duration-200",
                      role === r.v ? "border-primary bg-primary/5" : "border-border hover:border-primary/40")}>
                    <r.i className={cn("h-6 w-6", role === r.v ? "text-primary" : "text-muted-foreground")} />
                    <span className="text-center text-sm font-semibold">{t(`roles.${r.v}`)}</span>
                  </button>
                ))}
              </div>
            )}
            {isRegister && (
              <>
                <div><Label htmlFor="name">{t("auth.contactName")}</Label><Input id="name" required value={form.name} onChange={set("name")} className="mt-1.5" data-testid="register-name" /></div>
                <div><Label htmlFor="business">{t("auth.businessName")}</Label><Input id="business" required value={form.business_name} onChange={set("business_name")} className="mt-1.5" data-testid="register-business" /></div>
                <div><Label htmlFor="address">{t("auth.businessAddress")}</Label><Input id="address" value={form.address} onChange={set("address")} className="mt-1.5" data-testid="register-address" /></div>
                <div><Label htmlFor="phone">{t("auth.phone")}</Label><Input id="phone" type="tel" value={form.phone} onChange={set("phone")} className="mt-1.5" data-testid="register-phone" placeholder="+995 5XX XXX XXX" /></div>
                <div className="grid grid-cols-2 gap-3">
                  <div><Label>{t("reg.city")}</Label>
                    <div className="mt-1.5"><CityMultiSelect single value={form.city ? [form.city] : []} onChange={([city]) => setForm((f) => ({ ...f, city: city || "" }))} idPrefix="register-city" placeholder="—" /></div></div>
                  <div><Label htmlFor="idn">{role === "supplier" ? t("reg.idSupplier") : t("reg.identification")}</Label><Input id="idn" required value={form.identification_number} onChange={set("identification_number")} className="mt-1.5" data-testid="register-identification" placeholder="ს/კ" /></div>
                </div>
                {role === "supplier" && (
                  <div><Label>{t("prof.serviceCities")}</Label>
                    <div className="mt-1.5"><CityMultiSelect value={form.cities} onChange={(cities) => setForm((f) => ({ ...f, cities }))} idPrefix="register-cities" /></div></div>
                )}
                <fieldset className="rounded-lg border border-border p-3" data-testid="register-vat">
                  <legend className="px-1 text-sm font-medium">{t("vat.label")} *</legend>
                  <div className="flex gap-6">
                    {[[true, "vat.yes"], [false, "vat.no"]].map(([value, key]) => (
                      <label key={key} className="flex cursor-pointer items-center gap-2 text-sm">
                        <input type="radio" name="vat_registered" required checked={form.vat_registered === value} onChange={() => setForm((f) => ({ ...f, vat_registered: value }))} data-testid={`register-vat-${value ? "yes" : "no"}`} />
                        {t(key)}
                      </label>
                    ))}
                  </div>
                </fieldset>
                {role === "retailer" && (
                  <>
                    <div><Label htmlFor="est">{t("reg.establishmentType")}</Label>
                      <select id="est" value={form.establishment_type} onChange={set("establishment_type")} data-testid="register-establishment" className="mt-1.5 h-10 w-full rounded-md border border-input bg-background px-3 text-sm">
                        {ESTABLISHMENT_TYPES.map((e) => <option key={e} value={e}>{t(`est.${e}`)}</option>)}
                      </select>
                    </div>
                    {form.establishment_type === "other" && (
                      <div>
                        <Label htmlFor="establishment-type-other">{t("reg.establishmentTypeOther")}</Label>
                        <Input id="establishment-type-other" value={form.establishment_type_other} onChange={set("establishment_type_other")} required data-testid="register-establishment-other" />
                      </div>
                    )}
                  </>
                )}
                {role === "supplier" && (
                  <BusinessSectorCheckboxes value={form.business_sectors} onChange={(sectors) => setForm((f) => ({ ...f, business_sectors: sectors }))} idPrefix="reg-sector" />
                )}
                <div className="rounded-lg border border-border p-3">
                  <p className="mb-2 text-sm font-semibold">{t("reg.bankSection")}</p>
                  <div className="space-y-2">
                    <select value={form.bank_name} onChange={set("bank_name")} className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm" data-testid="register-bank-name">
                      <option value="">{t("reg.bankName")}</option>
                      {GEORGIAN_BANKS.map((b) => <option key={b} value={b}>{b}</option>)}
                    </select>
                    <GeorgianIbanField id="register-iban" value={form.iban} onChange={(iban) => setForm((current) => ({ ...current, iban }))} required testId="register-iban" />
                  </div>
                </div>
              </>
            )}
            <div><Label htmlFor="email">{t("auth.email")}</Label><Input id="email" type="email" required disabled={loading} value={form.email} onChange={set("email")} className="mt-1.5" data-testid="auth-email" placeholder="you@business.com" /></div>
            <div><Label htmlFor="password">{t("auth.password")}</Label><Input id="password" type="password" required disabled={loading} value={form.password} onChange={set("password")} className="mt-1.5" data-testid="auth-password" placeholder="••••••••" /></div>
            {mustChangePassword && (
              <>
                <div><Label htmlFor="new-password">{t("auth.newPassword")}</Label><Input id="new-password" type="password" required minLength={8} maxLength={72} value={newPassword} onChange={(event) => setNewPassword(event.target.value)} className="mt-1.5" data-testid="staff-new-password" /></div>
                <div><Label htmlFor="confirm-password">{t("auth.confirmPassword")}</Label><Input id="confirm-password" type="password" required minLength={8} maxLength={72} value={confirmPassword} onChange={(event) => setConfirmPassword(event.target.value)} className="mt-1.5" data-testid="staff-confirm-password" /></div>
              </>
            )}
            {isRegister && (
              <label className="flex items-start gap-2.5 text-sm" data-testid="register-terms-label">
                <input type="checkbox" checked={agreed} onChange={(e) => setAgreed(e.target.checked)} data-testid="register-terms-checkbox" className="mt-0.5 h-4 w-4 shrink-0 rounded border-input accent-primary" />
                <span className="text-muted-foreground">
                  {t("auth.consentTermsPrefix")}
                  <Link to="/terms" target="_blank" className="font-semibold text-primary hover:underline" data-testid="terms-link">{t("auth.terms")}</Link>
                  {t("auth.andRead")}
                  <Link to="/privacy" target="_blank" className="font-semibold text-primary hover:underline" data-testid="privacy-link">{t("auth.privacy")}</Link>
                </span>
              </label>
            )}
            {isRegister && role === "supplier" && (
              <div className="space-y-2 rounded-lg border border-border bg-muted/30 p-3 text-xs" data-testid="register-agreement-parties">
                <p className="font-semibold text-foreground">{t("auth.agreementParties")}</p>
                <p><span className="font-medium text-foreground">{t("auth.platformParty")}:</span> DistroLogistics · 01117060080 · 514070015 · distrologistics1@gmail.com</p>
                <div className="border-t border-border pt-2">
                  <p className="font-medium text-foreground">{t("auth.supplierParty")}:</p>
                  <p>{form.business_name || "—"} · {form.identification_number || "—"}</p>
                  <p>{form.name || "—"} · {form.email || "—"} · {form.phone || "—"}</p>
                  <p>{form.address || "—"}</p>
                </div>
              </div>
            )}
            {isRegister && role === "supplier" && (
              <label className="flex items-start gap-2.5 text-sm" data-testid="register-distributor-agreement-label">
                <input type="checkbox" checked={agreedDistributor} onChange={(event) => setAgreedDistributor(event.target.checked)} data-testid="register-distributor-agreement-checkbox" className="mt-0.5 h-4 w-4 shrink-0 rounded border-input accent-primary" />
                <span className="text-muted-foreground">
                  {t("auth.agreeDistributorPrefix")}
                  <Link to="/distributor-agreement" target="_blank" className="font-semibold text-primary hover:underline" data-testid="distributor-agreement-link">{t("auth.distributorAgreement")}</Link>
                </span>
              </label>
            )}
            <Button type="submit" className="h-11 w-full text-base" disabled={loading || (isRegister && (!agreed || (role === "supplier" && !agreedDistributor)))} data-testid="auth-submit">
              {loading ? <Loader2 className="h-5 w-5 animate-spin" /> : <>{isRegister ? t("auth.createAccount") : t("auth.signIn")} <ArrowRight className="ml-1.5 h-4 w-4" /></>}
            </Button>
            {!isRegister && <Button type="button" variant="outline" className="w-full" disabled={loading || !form.email || !form.password} onClick={viewAccountNotifications}>ანგარიშის შეტყობინებების ნახვა</Button>}
          </form>

          {!isRegister && <div className="mt-3 text-right">
            <Link to="/forgot-password" className="text-sm font-semibold text-primary hover:underline" data-testid="forgot-password-link">{t("passwordReset.forgotLink")}</Link>
          </div>}

          <p className="mt-6 text-center text-sm text-muted-foreground">
            {isRegister ? t("auth.alreadyHave") : t("auth.newToDistro")}
            <Link to={isRegister ? "/login" : "/register"} className="font-semibold text-primary hover:underline" data-testid="auth-switch-link">
              {isRegister ? t("auth.signIn") : t("auth.createOne")}
            </Link>
          </p>
        </div>
      </div>
    </div>
  );
}
