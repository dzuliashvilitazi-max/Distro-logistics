import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, requestErrorMessage } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { StatusBadge } from "@/components/StatusBadge";
import ProductImage from "@/components/ProductImage";
import { toast } from "sonner";
import { useI18n } from "@/context/I18nContext";

const money = (value) => value == null ? "—" : `₾${Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 })}`;
const text = (value) => value == null || value === "" ? "—" : String(value);

function Section({ title, children }) {
  return <section className="rounded-xl border border-border bg-card p-5"><h2 className="mb-4 text-lg font-semibold">{title}</h2>{children}</section>;
}

export default function AdminUserOverview() {
  const { t } = useI18n();
  const { id } = useParams();
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [page, setPage] = useState(1);
  const [productPage, setProductPage] = useState(1);
  const [activityPage, setActivityPage] = useState(1);
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [revision, setRevision] = useState(0);
  const [saving, setSaving] = useState(false);
  const [adminNote, setAdminNote] = useState("");
  const [specialTerms, setSpecialTerms] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    setError("");
    setData(null);
    api.get(`/admin/users/${encodeURIComponent(id)}/overview`, {
      params: { page, product_page: productPage, activity_page: activityPage, ...(start ? { start_date: start } : {}), ...(end ? { end_date: end } : {}) },
      signal: controller.signal,
    }).then((response) => {
      setData(response.data);
      setAdminNote(response.data.user.admin_note || "");
      setSpecialTerms(response.data.user.special_terms || "");
    }).catch((err) => {
      if (!controller.signal.aborted) setError(requestErrorMessage(err));
    });
    return () => controller.abort();
  }, [id, page, productPage, activityPage, start, end, revision]);

  const setStatus = async (status) => {
    let reason = "";
    if (status !== "active") {
      const input = window.prompt("მიუთითეთ მიზეზი", "");
      if (input === null) return;
      reason = input.trim();
      if (!reason) { toast.error("მიზეზის მითითება სავალდებულოა."); return; }
    }
    setSaving(true);
    try {
      const response = await api.put(`/admin/users/${encodeURIComponent(id)}/status`, { status, reason });
      toast.success("ანგარიშის სტატუსი განახლდა.");
      if (response.data.email_status === "pending") toast.message("ელფოსტა გაგზავნის რიგშია.");
      else if (response.data.email_status === "unavailable") toast.warning("ანგარიშს ელფოსტა არ აქვს.");
      setRevision((value) => value + 1);
    } catch (err) {
      toast.error(requestErrorMessage(err));
    } finally { setSaving(false); }
  };

  const saveNotes = async (event) => {
    event.preventDefault();
    setSaving(true);
    try {
      await api.put(`/admin/users/${encodeURIComponent(id)}/profile`, {
        admin_note: adminNote, special_terms: specialTerms,
      });
      toast.success("ადმინისტრაციული ინფორმაცია შენახულია.");
      setRevision((value) => value + 1);
    } catch (err) {
      toast.error(requestErrorMessage(err));
    } finally { setSaving(false); }
  };

  if (error) return <p role="alert" className="text-destructive">{error}</p>;
  if (!data) return <div className="h-64 animate-pulse rounded-xl bg-secondary" />;
  const account = data.user;
  const supplier = account.role === "supplier";
  const fields = [
    ["კომპანია", account.business_name], ["საკონტაქტო პირი", account.name],
    ["ელფოსტა", account.email], ["ტელეფონი", account.phone],
    ["საიდენტიფიკაციო ნომერი", account.identification_number], ["მისამართი", account.address],
    ["IBAN", account.iban], ["რეგისტრაცია", account.created_at], ["ბოლო აქტივობა", account.last_activity],
    ["ელფოსტა დადასტურებულია", account.email_verified === true ? "დიახ" : account.email_verified === false ? "არა" : "უცნობია"],
    ["ტელეფონის ვერიფიკაცია", "არ არის დანერგილი"],
    ["კატეგორიები", account.category],
  ];

  return <div className="space-y-5" data-testid="admin-user-overview">
    <Link to="/admin/users" className="text-sm text-primary hover:underline">← მომხმარებლები</Link>
    <div className="flex flex-wrap items-center gap-3"><h1 className="text-2xl font-bold">{account.business_name || account.name}</h1><StatusBadge status={account.status || "active"} /></div>
    {supplier && account.status === "suspended" && <p className="text-sm text-rose-500">შეჩერების წყარო: {account.suspension_source === "automatic" ? "ავტომატური" : "ადმინისტრატორი"} · მიზეზი: {text(account.status_reason)}</p>}
    <div className="flex flex-wrap gap-2">
      {account.status && account.status !== "active" && <Button disabled={saving} onClick={() => setStatus("active")}>გააქტიურება</Button>}
      {account.status === "pending" && <><Button disabled={saving} variant="outline" onClick={() => setStatus("rejected")}>უარყოფა</Button><Button disabled={saving} variant="outline" onClick={() => setStatus("pending_info")}>დამატებითი ინფორმაცია</Button></>}
      {(!account.status || account.status === "active") && <Button disabled={saving} variant="outline" onClick={() => setStatus("suspended")}>შეჩერება</Button>}
      {supplier && account.status === "suspended" && account.suspension_source === "automatic" && <Button disabled={saving} variant="outline" onClick={() => setStatus("suspended")}>ხელით შეჩერება</Button>}
      {account.status !== "blocked" && <Button disabled={saving} variant="outline" onClick={() => setStatus("blocked")}>დაბლოკვა</Button>}
    </div>
    <Section title="რეგისტრაცია და იდენტიფიკაცია">
      <dl className="grid gap-3 text-sm sm:grid-cols-2 lg:grid-cols-3">
        {fields.map(([label, value]) => <div key={label}><dt className="text-muted-foreground">{label}</dt><dd className="break-all font-medium">{text(value)}</dd></div>)}
      </dl>
    </Section>
    <Section title="შეკვეთები და ბრუნვა">
      <div className="mb-4 flex flex-wrap gap-3">
        <label className="text-xs">დან<Input type="date" value={start} onChange={(e) => { setStart(e.target.value); setPage(1); }} /></label>
        <label className="text-xs">მდე<Input type="date" value={end} onChange={(e) => { setEnd(e.target.value); setPage(1); }} /></label>
      </div>
      <div className="mb-4 grid gap-2 text-sm sm:grid-cols-3">
        <p>შეკვეთები: <strong>{data.summary.order_count}</strong></p>
        <p>ბრუნვა პლატფორმაზე: <strong>{money(data.summary.sales)}</strong></p>
        <p>შეკვეთების დავალიანება (სულ): <strong>{money(data.summary.outstanding_order_balance_all_time)}</strong></p>
      </div>
      <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>შეკვეთა</th><th>თარიღი</th><th>პარტნიორი</th><th>სტატუსი</th><th>თანხა</th><th>პროდუქტები</th></tr></thead><tbody>
        {data.orders.map((order) => <tr key={order.id} className="border-t border-border"><td className="py-2">{order.order_no || order.id}{(order.external_order || order.source === "external") && " · გარე"}</td><td>{text(order.created_at)}</td><td>{text(supplier ? order.retailer_name : order.supplier_name)}</td><td>{text(order.status)}</td><td>{money(order.total)}</td><td>{(order.items || []).map((item, index) => <div key={`${item.product_id || index}-${index}`}>{text(item.name)} × {text(item.quantity)}</div>)}</td></tr>)}
      </tbody></table></div>
      <div className="mt-4 flex gap-2"><Button variant="outline" size="sm" disabled={page === 1} onClick={() => setPage(page - 1)}>წინა</Button><span className="py-2 text-sm">{page}</span><Button variant="outline" size="sm" disabled={page * data.page_size >= data.summary.order_count} onClick={() => setPage(page + 1)}>შემდეგი</Button></div>
    </Section>
    {supplier && data.billing && <Section title="პლატფორმის საკომისიო">
      <div className="grid gap-3 text-sm sm:grid-cols-2 lg:grid-cols-4">
        <p>მიმდინარე განაკვეთი: <strong>{data.billing.rate}% ({data.billing.rate_source})</strong></p>
        <p>გადახდილი (სულ): <strong>{money(data.billing.paid)}</strong></p>
        <p>გადაუხდელი ინვოისები (სულ): <strong>{money(data.billing.unpaid_invoices)}</strong></p>
        <p>დასრულებული, არაინვოისირებული (სულ): <strong>{money(data.billing.unbilled_delivered)}</strong></p>
      </div>
      <p className="mt-3 text-sm">არჩეულ პერიოდში დასრულებული შეკვეთების საკომისიო: {money(data.summary.delivered_commission)}</p>
      {(data.billing.overdue_invoices || []).length > 0 && <div className="mt-3 text-sm">
        <p className="font-semibold">ვადაგადაცილებული ინვოისები</p>
        <ul>{data.billing.overdue_invoices.map((invoice) => <li key={invoice.id}>{text(invoice.invoice_no || invoice.id)} · {text(invoice.due_date)} · {money(invoice.balance)}</li>)}</ul>
      </div>}
      <Link to="/admin/financials" className="mt-3 inline-block text-sm text-primary hover:underline">საკომისიოს მართვა</Link>
    </Section>}
    {supplier && <Section title={`პროდუქტები (${data.product_count})`}>
      <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>პროდუქტი</th><th>კატეგორია</th><th>ფასი</th><th>მარაგი</th><th>მინ. რაოდენობა</th><th>აქტიური</th></tr></thead><tbody>
        {data.products.map((product) => <tr key={product.id} className="border-t border-border"><td className="py-2"><div className="flex items-center gap-2"><ProductImage image={product.image} name={product.name} category={product.category} className="h-10 w-10 rounded object-cover" />{text(product.name)}</div></td><td>{text(product.category)}</td><td>{money(product.price_per_unit)}</td><td>{text(product.stock)}</td><td>{text(product.moq)}</td><td>{product.active === false ? "არა" : "დიახ"}</td></tr>)}
      </tbody></table></div>
      <div className="mt-4 flex gap-2"><Button variant="outline" size="sm" disabled={productPage === 1} onClick={() => setProductPage(productPage - 1)}>წინა</Button><span className="py-2 text-sm">{productPage}</span><Button variant="outline" size="sm" disabled={productPage * data.page_size >= data.product_count} onClick={() => setProductPage(productPage + 1)}>შემდეგი</Button></div>
    </Section>}
    <Section title="დაკავშირებული პარტნიორები და პირობები">
      <div className="space-y-2 text-sm">{data.connections.map((connection) => <div key={connection.id} className="rounded border border-border p-3">
        <Link className="font-semibold text-primary hover:underline" to={`/admin/users/${encodeURIComponent(supplier ? connection.store_id : connection.distributor_id)}`}>{connection.partner_name || (supplier ? connection.store_id : connection.distributor_id)}</Link>
        <span> · {text(connection.status)}</span>
        {connection.credit_terms && <p className="mt-1 text-muted-foreground">
          {connection.credit_terms.consignment_enabled === false ? t("finance.consignmentDisabled") : t("finance.consignmentEnabled")} ·
          {" "}{t("finance.creditLimit")}: {connection.credit_terms.credit_limit == null ? t("finance.unlimited") : money(connection.credit_terms.credit_limit)} ·
          {" "}{t("finance.paymentTerms")}: {connection.credit_terms.payment_due_days == null ? t("finance.noDeadline") : t("finance.termsDays").replace("{count}", text(connection.credit_terms.payment_due_days))}
        </p>}
      </div>)}</div>
    </Section>
    <Section title="ადმინისტრაციული შენიშვნები">
      <form className="space-y-3" onSubmit={saveNotes}>
        <label className="block text-sm">შენიშვნა<textarea maxLength={5000} value={adminNote} onChange={(event) => setAdminNote(event.target.value)} className="mt-1 min-h-20 w-full rounded-md border border-input bg-background p-2" /></label>
        <label className="block text-sm">სპეციალური პირობები<textarea maxLength={5000} value={specialTerms} onChange={(event) => setSpecialTerms(event.target.value)} className="mt-1 min-h-20 w-full rounded-md border border-input bg-background p-2" /></label>
        <Button type="submit" disabled={saving}>შენახვა</Button>
      </form>
    </Section>
    <Section title="სტატუსის ისტორია">
      <div className="space-y-2 text-sm">{[...(data.status_history || [])].reverse().map((entry, index) => <p key={`${entry.changed_at}-${index}`}>{text(entry.changed_at)} · {text(entry.previous_status)} → {text(entry.status)} · {entry.source === "automatic" ? "ავტომატური" : "ადმინისტრატორი"} · {text(entry.changed_by_name || entry.changed_by)} {entry.reason ? `· ${entry.reason}` : ""}</p>)}</div>
    </Section>
    <Section title="ანგარიშის აქტივობა">
      <div className="space-y-2 text-sm">{data.activity.map((entry) => <p key={entry.id}>{text(entry.created_at)} · {text(entry.action)} · {text(entry.actor_id)}{entry.entity_id ? ` · ${entry.entity_id}` : ""}</p>)}</div>
      <div className="mt-3 flex gap-2">
        <Button variant="outline" disabled={activityPage <= 1} onClick={() => setActivityPage((value) => value - 1)}>წინა</Button>
        <Button variant="outline" disabled={activityPage * data.page_size >= data.activity_count} onClick={() => setActivityPage((value) => value + 1)}>შემდეგი</Button>
      </div>
    </Section>
    <Section title="ადმინისტრაციული აქტივობა (ბოლო 100)">
      <div className="space-y-2 text-sm">{data.audit_log.map((entry) => <p key={entry.id}>{text(entry.created_at)} · {text(entry.action)} · {text(entry.actor_name || entry.actor_id)}{entry.email_delivery && ` · Email: ${entry.email_delivery.status} (${entry.email_delivery.attempts})`}</p>)}</div>
    </Section>
  </div>;
}
