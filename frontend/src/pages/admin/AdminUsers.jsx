import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, formatApiError } from "@/lib/api";
import { useI18n } from "@/context/I18nContext";
import { StatusBadge } from "@/components/StatusBadge";
import { Check, Ban, RotateCcw, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { toast } from "sonner";
import { cn } from "@/lib/utils";

const TABS = [["all", "usr.all"], ["retailer", "usr.retailers"], ["supplier", "usr.suppliers"], ["admin", "usr.admins"]];
const STATUS_TABS = [
  ["all", "ყველა"],
  ["pending", "მოლოდინში"],
  ["pending_info", "დამატებითი ინფორმაცია"],
  ["active", "აქტიური"],
  ["rejected", "უარყოფილი"],
  ["suspended", "შეჩერებული"],
  ["blocked", "დაბლოკილი"],
];

export default function AdminUsers() {
  const { t } = useI18n();
  const [users, setUsers] = useState([]);
  const [tab, setTab] = useState("all");
  const [statusTab, setStatusTab] = useState("all");
  const [deletingId, setDeletingId] = useState(null);

  const load = () => api.get(`/admin/users?role=${tab}`).then((r) => setUsers(r.data));
  useEffect(() => { load(); }, [tab]);

  const setStatus = async (id, status) => {
    let reason = "";
    if (["rejected", "suspended", "blocked", "pending_info"].includes(status)) {
      reason = window.prompt(status === "rejected" ? "უარყოფის მიზეზი" : "მიზეზი / ადმინისტრაციული შენიშვნა", "") || "";
      if (!reason.trim()) {
        toast.error("მიზეზის მითითება სავალდებულოა.");
        return;
      }
    }
    try {
      const { data } = await api.put(`/admin/users/${id}/status`, { status, reason });
      toast.success(status === "active" ? t("usr.approved") : t("usr.updated"));
      if (data.email_status === "pending") toast.message("ელფოსტა გაგზავნის რიგშია.");
      else if (data.email_status === "unavailable") toast.warning("ანგარიშს ელფოსტა არ აქვს.");
      load();
    }
    catch (e) { toast.error(formatApiError(e.response?.data?.detail)); }
  };

  const deleteUser = async (user) => {
    if (!window.confirm("ნამდვილად გსურთ მომხმარებლის წაშლა?")) return;
    setDeletingId(user.id);
    try {
      await api.delete(`/admin/users/${encodeURIComponent(user.id)}`);
      setUsers((current) => current.filter((item) => item.id !== user.id));
      toast.success("მომხმარებელი წაიშალა.");
    } catch (e) { toast.error(formatApiError(e.response?.data?.detail)); }
    finally { setDeletingId(null); }
  };

  const pending = users.filter((u) => u.role !== "admin" && u.status === "pending");
  const visibleUsers = statusTab === "all" ? users : users.filter((u) => (u.status || "active") === statusTab);

  return (
    <div>
      <h1 className="mb-6 text-2xl font-bold tracking-tight sm:text-3xl">{t("usr.title")}</h1>

      {pending.length > 0 && (
        <div className="mb-6 rounded-xl border border-processing/30 bg-processing/5 p-5" data-testid="approval-queue">
          <h3 className="text-lg font-semibold text-processing">{t("usr.approvalQueue")} ({pending.length})</h3>
          <div className="mt-3 space-y-2">
            {pending.map((u) => (
              <div key={u.id} className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card px-4 py-3">
                <div><p className="font-semibold">{u.business_name}</p><p className="font-mono text-xs text-muted-foreground">{u.email} · {u.address}</p></div>
                <div className="flex gap-2">
                  <Button size="sm" onClick={() => setStatus(u.id, "active")} data-testid={`approve-supplier-${u.id}`}><Check className="mr-1 h-4 w-4" /> {t("usr.approve")}</Button>
                  <Button size="sm" variant="outline" className="text-rose-500 hover:bg-rose-500/10" onClick={() => setStatus(u.id, "rejected")} data-testid={`reject-supplier-${u.id}`}><Ban className="mr-1 h-4 w-4" /> {t("usr.reject")}</Button>
                  <Button size="sm" variant="outline" onClick={() => setStatus(u.id, "pending_info")}>დამატებითი ინფორმაცია</Button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <div className="mb-5 flex flex-wrap gap-2">
        {TABS.map(([v, lk]) => (
          <button key={v} onClick={() => setTab(v)} data-testid={`user-tab-${v}`}
            className={cn("rounded-full border px-4 py-1.5 text-sm font-medium transition-colors duration-200", tab === v ? "border-primary bg-primary text-primary-foreground" : "border-border text-muted-foreground hover:text-foreground")}>{t(lk)}</button>
        ))}
      </div>
      <div className="mb-5 flex flex-wrap gap-2">
        {STATUS_TABS.map(([value, label]) => (
          <button key={value} onClick={() => setStatusTab(value)}
            className={cn("rounded-md border px-3 py-1.5 text-xs font-medium", statusTab === value ? "border-primary bg-primary/10 text-primary" : "border-border text-muted-foreground")}>
            {label}
          </button>
        ))}
      </div>

      <div className="overflow-x-auto rounded-xl border border-border bg-card">
        <table className="w-full text-sm">
          <thead className="border-b border-border bg-secondary/50"><tr className="text-left font-mono text-[11px] uppercase tracking-wider text-muted-foreground">
            <th className="px-4 py-3">{t("common.business")}</th><th className="px-4 py-3">{t("common.email")}</th><th className="px-4 py-3">{t("common.role")}</th><th className="px-4 py-3">{t("common.status")}</th><th className="px-4 py-3 text-right">{t("common.actions")}</th>
          </tr></thead>
          <tbody>
            {visibleUsers.map((u) => (
              <tr key={u.id} data-testid={`user-row-${u.id}`} className="border-b border-border/50 last:border-0">
                <td className="px-4 py-3 font-medium">
                  {u.role === "supplier" || u.role === "retailer"
                    ? <Link className="text-primary hover:underline" to={`/admin/users/${encodeURIComponent(u.id)}`}>{u.business_name || u.name}</Link>
                    : u.business_name}
                </td>
                <td className="px-4 py-3 text-muted-foreground">{u.email}</td>
                <td className="px-4 py-3"><span className="rounded-full border border-primary/30 bg-primary/10 px-2 py-0.5 font-mono text-[10px] font-semibold text-primary">{t(`roles.${u.role}`)}</span></td>
                <td className="px-4 py-3"><StatusBadge status={u.status || "active"} /></td>
                <td className="px-4 py-3"><div className="flex justify-end gap-1.5">
                  {u.role !== "admin" && (u.status === "active"
                    ? <Button size="sm" variant="outline" className="text-rose-500 hover:bg-rose-500/10" onClick={() => setStatus(u.id, "suspended")} data-testid={`suspend-user-${u.id}`}><Ban className="mr-1 h-3.5 w-3.5" /> {t("usr.suspend")}</Button>
                    : <Button size="sm" variant="outline" onClick={() => setStatus(u.id, "active")} data-testid={`activate-user-${u.id}`}><RotateCcw className="mr-1 h-3.5 w-3.5" /> {t("usr.activate")}</Button>)}
                  {u.role !== "admin" && u.status !== "blocked" && (
                    <Button size="sm" variant="ghost" className="text-rose-500" onClick={() => setStatus(u.id, "blocked")} data-testid={`block-user-${u.id}`}>დაბლოკვა</Button>
                  )}
                  <Button type="button" size="icon" variant="ghost" className="h-8 w-8 text-destructive hover:bg-destructive/10" onClick={() => deleteUser(u)} disabled={deletingId === u.id} aria-label="მომხმარებლის წაშლა" title="მომხმარებლის წაშლა" data-testid={`delete-user-${u.id}`}><Trash2 className="h-4 w-4" /></Button>
                </div></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

    </div>
  );
}
