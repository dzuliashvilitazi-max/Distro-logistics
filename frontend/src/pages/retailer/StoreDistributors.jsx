import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, requestErrorMessage } from "@/lib/api";
import { LogoAvatar } from "@/components/BusinessLogo";
import ProductImage from "@/components/ProductImage";
import DistributorCategoryBadges from "@/components/DistributorCategoryBadges";
import StoreOfferPrice from "@/components/StoreOfferPrice";
import { useCart } from "@/context/CartContext";
import { useStoreBranch } from "@/context/StoreBranchContext";
import { OrderDialog } from "@/pages/retailer/Catalog";
import ProductFilterBar from "@/components/ProductFilterBar";
import { filterAndSortProducts, productCategoryOptions } from "@/lib/productFilters";
import { categoryKey } from "@/lib/i18n";
import { canAddStock, stockStatus } from "@/lib/stockStatus.mjs";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter } from "@/components/ui/dialog";
import { ArrowLeft, Check, Package, X } from "lucide-react";
import { toast } from "sonner";
import { useI18n } from "@/context/I18nContext";
import { DistributorOrderControl } from "@/components/SuspensionNotice";

export default function StoreDistributors() {
  const { t } = useI18n();
  const { addItem, items } = useCart();
  const { activeBranch } = useStoreBranch();
  const [distributors, setDistributors] = useState([]);
  const [incomingInvitations, setIncomingInvitations] = useState([]);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState(null);
  const [products, setProducts] = useState([]);
  const [categorySources, setCategorySources] = useState([]);
  const [loadingProducts, setLoadingProducts] = useState(false);
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState("");
  const [priceSort, setPriceSort] = useState("default");
  const [packageType, setPackageType] = useState("");
  const [packageSize, setPackageSize] = useState("");
  const [stockFilter, setStockFilter] = useState("all");
  const [stockRefreshError, setStockRefreshError] = useState(false);
  const [orderProduct, setOrderProduct] = useState(null);
  const [disconnecting, setDisconnecting] = useState(null);
  const [busy, setBusy] = useState(false);
  const [respondingId, setRespondingId] = useState("");
  const addingRef = useRef(false);
  const catalogVersion = useRef(0);
  const refreshVersion = useRef(0);

  const loadConnections = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await api.get("/connections/mine");
      setDistributors(data.filter((connection) => connection.status === "APPROVED"));
      setIncomingInvitations(data.filter((connection) => connection.status === "PENDING" && connection.requested_by_role === "supplier"));
    } catch (error) {
      toast.error(requestErrorMessage(error));
    } finally {
      setLoading(false);
    }
  }, []);

  const respondToInvitation = async (connection, status) => {
    setRespondingId(connection.id);
    try {
      await api.patch("/connections/respond-invitation", { connection_id: connection.id, status });
      toast.success(status === "APPROVED" ? "თანამშრომლობის მოწვევა მიღებულია" : "თანამშრომლობის მოწვევა უარყოფილია");
      await loadConnections();
    } catch (error) {
      toast.error(requestErrorMessage(error));
    } finally {
      setRespondingId("");
    }
  };

  const disconnect = async () => {
    setBusy(true);
    try {
      await api.delete(`/connections/${encodeURIComponent(disconnecting.id)}`);
      setDistributors((list) => list.filter((c) => c.id !== disconnecting.id));
      toast.success("კავშირი გაუქმებულია");
      setDisconnecting(null);
    } catch (error) {
      toast.error(requestErrorMessage(error));
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => { loadConnections(); }, [loadConnections]);

  useEffect(() => {
    if (!selected) return;
    let live = true;
    setLoadingProducts(true);
    setProducts([]);
    setCategorySources([]);
    const refresh = () => {
      const version = ++refreshVersion.current;
      return api.get("/products", { params: { supplier_id: selected.distributor_id, branch_id: activeBranch?.id } })
      .then(({ data }) => {
        if (!Array.isArray(data)) throw new Error(t("catalog.loadError"));
        if (live && version === refreshVersion.current) { setProducts(data); setStockRefreshError(false); }
      })
      .catch((error) => { if (live && version === refreshVersion.current) { setStockRefreshError(true); toast.error(requestErrorMessage(error)); } })
      .finally(() => { if (live && version === refreshVersion.current) setLoadingProducts(false); });
    };
    refresh();
    const timer = window.setInterval(refresh, 30000);
    api.get("/categories/options")
      .then(({ data }) => {
        if (!live) return;
        setCategorySources(Array.isArray(data) ? data : []);
        setCategory("");
      })
      .catch(() => live && setCategorySources([]));
    return () => { live = false; catalogVersion.current += 1; window.clearInterval(timer); };
  }, [selected, activeBranch?.id, t]);

  useEffect(() => {
    setCategory("");
    setPriceSort("default");
    setPackageType("");
    setPackageSize("");
    setStockFilter("all");
  }, [selected?.distributor_id]);

  const name = (c) => c.distributor?.business_name || c.distributor?.name || c.distributor_id;
  const visible = useMemo(() => filterAndSortProducts(products, {
    query: search, sortBy: priceSort, packageType, packageSize, category, categories: categorySources,
  }).filter((p) => stockFilter === "all" || stockStatus(p.stock) === stockFilter),
  [products, search, priceSort, packageType, packageSize, category, categorySources, stockFilter]);
  const categoryOptions = useMemo(() => productCategoryOptions(products, categorySources), [products, categorySources]);
  const currentOrderProduct = orderProduct && products.find((p) => p.id === orderProduct.id);
  const addToCart = async (product, qty) => {
    if (addingRef.current) return;
    addingRef.current = true;
    const catalog = catalogVersion.current;
    const version = ++refreshVersion.current;
    try {
      const { data } = await api.get("/products", { params: { supplier_id: selected.distributor_id, branch_id: activeBranch?.id } });
      if (catalog !== catalogVersion.current) return;
      if (!Array.isArray(data)) throw new Error(t("catalog.loadError"));
      if (version === refreshVersion.current) { setProducts(data); setStockRefreshError(false); }
      const fresh = data.find((p) => p.id === product.id);
      const existing = items.find((item) => item.product_id === product.id)?.quantity || 0;
      if (!fresh || fresh.isLocked || fresh.can_order === false || !canAddStock(fresh.stock, qty, existing)) {
        toast.error(t("catalog.stockChanged"));
        return;
      }
      addItem(fresh, qty);
      toast.success(`${qty} × ${fresh.name} — ${t("catalog.addedToCart")}`);
      setOrderProduct(null);
    } catch (error) {
      if (catalog === catalogVersion.current) {
        setStockRefreshError(true);
        toast.error(requestErrorMessage(error));
      }
    } finally {
      addingRef.current = false;
    }
  };

  return (
    <div>
      <div className="mb-6">
        <h1 className="text-2xl font-bold tracking-tight sm:text-3xl">ჩემი დისტრიბუტორები</h1>
        <p className="mt-1 text-sm text-muted-foreground">დადასტურებული პარტნიორები და მათი ექსკლუზიური კატალოგი.</p>
      </div>

      {incomingInvitations.length > 0 && (
        <section className="mb-6 space-y-3" aria-label="შემომავალი თანამშრომლობის მოწვევები" data-testid="incoming-connection-invitations">
          <div className="flex items-center justify-between gap-3">
            <div>
              <h2 className="text-lg font-semibold">თანამშრომლობის მოწვევები</h2>
              <p className="mt-1 text-xs text-muted-foreground">დადასტურების შემდეგ დისტრიბუტორის კატალოგსა და ფასებზე წვდომა გაგეხსნებათ.</p>
            </div>
            <span className="rounded-md border border-processing/30 bg-processing/10 px-2.5 py-1 font-mono text-xs font-bold text-processing">{incomingInvitations.length}</span>
          </div>
          <div className="grid gap-3 md:grid-cols-2">
            {incomingInvitations.map((connection) => {
              const distributorName = connection.distributor?.business_name || connection.distributor?.name || connection.distributor_id;
              return (
                <article key={connection.id} className="flex flex-col justify-between gap-4 rounded-lg border border-border bg-card p-4 sm:flex-row sm:items-center" data-testid={`incoming-invitation-${connection.id}`}>
                  <div className="min-w-0">
                    <h3 className="truncate text-sm font-semibold">{distributorName}</h3>
                    <p className="mt-1 text-xs text-muted-foreground">{[connection.distributor?.city, ...(connection.distributor?.servedSectors || connection.distributor?.business_sectors || [])].filter(Boolean).join(" · ")}</p>
                  </div>
                  <div className="flex shrink-0 gap-2">
                    <Button size="sm" disabled={respondingId === connection.id} onClick={() => respondToInvitation(connection, "APPROVED")} data-testid={`accept-invitation-${connection.id}`}>
                      <Check className="mr-1.5 h-4 w-4" />მიღება
                    </Button>
                    <Button size="sm" variant="outline" disabled={respondingId === connection.id} onClick={() => respondToInvitation(connection, "REJECTED")} data-testid={`reject-invitation-${connection.id}`}>
                      <X className="mr-1.5 h-4 w-4" />უარყოფა
                    </Button>
                  </div>
                </article>
              );
            })}
          </div>
        </section>
      )}

      {!selected && (loading ? <p className="py-10 text-center text-sm text-muted-foreground">იტვირთება...</p>
        : distributors.length === 0 ? <p className="rounded-xl border border-dashed border-border py-16 text-center text-sm text-muted-foreground">დადასტურებული დისტრიბუტორები არ გაქვთ. გამოაგზავნეთ მოთხოვნა კატალოგიდან.</p>
        : <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {distributors.map((c) => (
            <div key={c.distributor_id} className="flex flex-col rounded-lg border border-border bg-card transition-colors hover:border-primary/50">
              <button type="button" onClick={() => { setSearch(""); setCategory(""); setSelected(c); }} data-testid={`my-distributor-${c.distributor_id}`}
                className="flex min-h-24 flex-1 flex-col justify-between rounded-t-lg p-4 text-left hover:bg-secondary/40">
                <span className="flex items-center gap-2.5"><LogoAvatar logo={c.distributor?.logo_url} name={name(c)} className="h-9 w-9 shrink-0 text-sm" /><span className="font-semibold">{name(c)}</span></span>
                <span className="mt-2 flex w-full items-center justify-between text-xs text-muted-foreground">
                  <span>{c.distributor?.city}</span>
                  {Number(c.discount_percent) > 0 && <Badge variant="secondary">-{Number(c.discount_percent)}%</Badge>}
                </span>
                {c.distributor?.status === "suspended" && <span className="mt-2 text-xs font-semibold text-rose-500">შეჩერებულია</span>}
              </button>
              {(c.distributor?.categories?.length > 0 || c.distributor?.product_count != null || String(c.distributor?.description || "").trim()) && <div className="space-y-2 border-t border-border px-4 py-3">
                {c.distributor?.categories?.length > 0 && <div>
                  <p className="text-[11px] font-medium text-muted-foreground">{t("distributor.productCategories")}</p>
                  <DistributorCategoryBadges categories={c.distributor.categories} />
                </div>}
                {c.distributor?.product_count != null && <p className="text-xs font-medium text-foreground">
                  {Number(c.distributor.product_count)} {t("catalog.productsCount")}
                </p>}
                {String(c.distributor?.description || "").trim() && <p className="line-clamp-2 text-xs leading-relaxed text-muted-foreground">{String(c.distributor.description).trim()}</p>}
              </div>}
              <div className="space-y-1 border-t border-border px-4 py-3 text-xs text-muted-foreground"
                data-testid={`distributor-order-terms-${c.distributor_id}`}>
                {c.distributor?.minimum_order_enabled && c.distributor.minimum_order_amount != null
                  ? <p>{t("minimumOrder.title")}: ₾{Number(c.distributor.minimum_order_amount).toFixed(2)}</p>
                  : <p>{t("minimumOrder.none")}</p>}
                {c.credit_terms?.consignment_enabled
                  ? <p>{t("payment.consignment")}: {t("finance.creditLimit")} {c.credit_terms.credit_limit == null
                    ? t("finance.unlimited") : `₾${Number(c.credit_terms.credit_limit).toFixed(2)}`} · {t("finance.paymentTerms")} {c.credit_terms.payment_due_days == null
                    ? t("finance.noDeadline") : t("finance.termsDays").replace("{count}", String(c.credit_terms.payment_due_days))}</p>
                  : <p>{t("finance.consignmentDisabled")}</p>}
              </div>
              <div className="border-t border-border p-2">
                <Button size="sm" variant="ghost" className="w-full text-rose-500" onClick={() => setDisconnecting(c)} data-testid={`disconnect-${c.distributor_id}`}>🗑️ კავშირის გაუქმება</Button>
              </div>
            </div>
          ))}
        </div>)}

      {selected && <section className="min-w-0">
        <div className="mb-4 flex flex-wrap items-center gap-3">
          <Button variant="ghost" onClick={() => { setSelected(null); setCategory(""); }}><ArrowLeft className="mr-2 h-4 w-4" />უკან</Button>
          <h2 className="text-lg font-semibold">{name(selected)}</h2>
        </div>
        <div className="mb-3 flex min-w-0 flex-col gap-3 lg:flex-row lg:items-center">
          <ProductFilterBar
            products={products}
            query={search}
            onQueryChange={setSearch}
            sortBy={priceSort}
            onSortChange={setPriceSort}
            packageType={packageType}
            onPackageTypeChange={setPackageType}
            packageSize={packageSize}
            onPackageSizeChange={setPackageSize}
          />
          <label className="text-sm">
            <span className="sr-only">{t("common.stock")}</span>
            <select value={stockFilter} onChange={(event) => setStockFilter(event.target.value)} className="h-9 rounded-md border border-input bg-background px-2">
              <option value="all">{t("catalog.allStock")}</option>
              <option value="in">{t("catalog.inStock")}</option>
              <option value="low">{t("catalog.lowStock")}</option>
              <option value="out">{t("catalog.outOfStock")}</option>
            </select>
          </label>
        </div>
        <div role="group" aria-label={t("catalog.category")} data-testid="product-category-pills"
          className="mb-4 flex w-full min-w-0 flex-nowrap gap-2 overflow-x-auto py-1 pr-3 [-webkit-overflow-scrolling:touch] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
          {[{ value: "", label: t("usr.all"), count: products.length }, ...categoryOptions.map((option) => ({
            ...option, label: option.label === "Other" ? t("catalog.otherCategory") : t(categoryKey(option.label)),
          }))].map((option) => (
            <button key={option.value} type="button" aria-pressed={category === option.value}
              onClick={() => setCategory(option.value)}
              className={`shrink-0 whitespace-nowrap rounded-full border px-3 py-1.5 text-[13px] font-medium leading-5 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary ${category === option.value
                ? "border-gray-900 bg-gray-900 text-white"
                : "border-gray-300 bg-white text-gray-900 hover:bg-gray-100"}`}>
              {option.label} ({option.count})
            </button>
          ))}
        </div>
        {stockRefreshError && <p role="alert" className="mb-3 text-sm text-destructive">{t("catalog.stockRefreshError")}</p>}
        {loadingProducts ? <p className="py-10 text-center text-sm text-muted-foreground">იტვირთება...</p>
          : visible.length === 0 ? <div className="flex flex-col items-center rounded-xl border border-dashed border-border py-16 text-center"><Package className="h-10 w-10 text-muted-foreground" /><p className="mt-3 text-sm text-muted-foreground">პროდუქტები არ მოიძებნა</p></div>
          : <div className="grid max-w-7xl auto-rows-fr grid-cols-1 gap-3 min-[360px]:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
            {visible.map((p) => {
              const status = stockStatus(p.stock);
              const statusClass = { in: "bg-emerald-100 text-emerald-800", low: "bg-amber-100 text-amber-900", out: "bg-rose-100 text-rose-800", unknown: "bg-secondary text-muted-foreground" }[status];
              const statusLabel = { in: t("catalog.inStock"), low: t("catalog.lowStock"), out: t("catalog.outOfStock"), unknown: t("catalog.stockUnknown") }[status];
              return (
              <div key={p.id} data-testid={`exclusive-product-${p.id}`} className="flex h-full flex-col overflow-hidden rounded-xl border border-border bg-card">
                <div className="flex aspect-[4/3] items-center justify-center bg-secondary p-3">
                  <ProductImage image={p.image} name={p.name} category={p.category} alt={p.name} className="h-full w-full object-contain" />
                </div>
                <div className="flex flex-1 flex-col p-4">
                  <h3 className="line-clamp-2 text-sm font-semibold">{p.name}</h3>
                  <span className={`mt-2 w-fit rounded-full px-2 py-1 text-xs font-medium ${statusClass}`}>{statusLabel}</span>
                  {String(p.description || "").trim() && <p className="mt-1 line-clamp-2 text-xs leading-relaxed text-muted-foreground">{String(p.description).trim()}</p>}
                  {(p.sku || p.barcode) && <p className="mt-1 line-clamp-2 break-all font-mono text-[10px] text-muted-foreground">
                    {p.sku && <span>{t("catalog.sku")}: {p.sku}</span>}{p.sku && p.barcode && <span> · </span>}{p.barcode && <span>{t("catalog.barcode")}: {p.barcode}</span>}
                  </p>}
                  <div className="mt-auto pt-3">
                    {p.active_offer && p.active_offer_applied !== false
                      ? <StoreOfferPrice product={p} compact /> : <>
                        <p className="text-xl font-extrabold">₾{Number(p.price_per_unit).toFixed(2)}</p>
                        {p.base_price != null && Number(p.base_price) !== Number(p.price_per_unit) &&
                          <p className="font-mono text-[11px] text-muted-foreground line-through">₾{Number(p.base_price).toFixed(2)}</p>}
                      </>}
                    <p className="line-clamp-1 break-all text-xs text-muted-foreground">{t("catalog.unit")}: {p.unit || "—"}</p>
                    {p.moq != null && <p className="line-clamp-1 break-all font-mono text-[11px] text-muted-foreground">{t("catalog.moq")} {p.moq}{p.unit ? ` ${p.unit}` : ""}</p>}
                    <DistributorOrderControl suspended={p.supplier_suspended}><Button className="mt-3 h-auto min-h-10 w-full whitespace-normal text-center text-xs" disabled={stockRefreshError || status === "out" || status === "unknown" || p.isLocked || p.can_order === false || Number(p.moq || 1) > Number(p.stock)} onClick={() => setOrderProduct(p)} data-testid={`exclusive-order-${p.id}`}>
                      {t("catalog.addToCart")}
                    </Button></DistributorOrderControl>
                  </div>
                </div>
              </div>
            ); })}
          </div>}
      </section>}

      <Dialog open={!!disconnecting} onOpenChange={(o) => !o && setDisconnecting(null)}>
        <DialogContent className="bg-card sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{disconnecting && name(disconnecting)}</DialogTitle>
            <DialogDescription>ნამდვილად გსურთ პარტნიორობის გაუქმება? ექსკლუზიური ფასები აღარ იქნება ხელმისაწვდომი.</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDisconnecting(null)}>გაუქმება</Button>
            <Button variant="destructive" disabled={busy} onClick={disconnect} data-testid="confirm-disconnect">კავშირის გაუქმება</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <OrderDialog product={currentOrderProduct || null} existingQuantity={items.find((item) => item.product_id === orderProduct?.id)?.quantity || 0}
        disabled={stockRefreshError} onClose={() => setOrderProduct(null)} onAdd={addToCart} />
    </div>
  );
}
