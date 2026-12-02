import { Badge } from "@/components/ui/badge";
import { tierPrice } from "@/lib/api";
import { useI18n } from "@/context/I18nContext";

export function storeOfferPrices(product, quantity = 1) {
  const offer = product?.active_offer;
  if (!offer || product.active_offer_applied === false) return null;
  const offerPrice = Number(tierPrice(product, quantity));
  if (!Number.isFinite(offerPrice) || offerPrice < 0) return null;
  const rawRegularPrice = Number(tierPrice({
    price_per_unit: offer.regular_price ?? product.base_price,
    tier_pricing: offer.regular_tier_pricing || [],
  }, quantity));
  const regularPrice = Number.isFinite(rawRegularPrice) && rawRegularPrice >= 0 ? rawRegularPrice : null;
  return {
    offerPrice,
    regularPrice,
    saving: regularPrice == null ? 0 : Math.max(0, regularPrice - offerPrice),
    savingPercent: regularPrice > 0 ? Math.max(0, (regularPrice - offerPrice) / regularPrice * 100) : 0,
    hasSaving: regularPrice != null && regularPrice > offerPrice,
  };
}

export default function StoreOfferPrice({ product, quantity = 1, compact = false }) {
  const { t } = useI18n();
  const prices = storeOfferPrices(product, quantity);
  if (!prices) return null;

  return (
    <div className="space-y-1.5" data-testid={`store-offer-price-${product.id}`}>
      <Badge className="max-w-full whitespace-normal border-amber-500/30 bg-amber-500/10 text-amber-600">
        {t("offer.forThisStore")}
      </Badge>
      <p className={`${compact ? "text-lg" : "text-xl"} font-extrabold text-rose-600`}>
        ₾{prices.offerPrice.toFixed(2)}
      </p>
      {prices.hasSaving ? (
        <p className="flex flex-wrap items-center gap-x-2 text-xs">
          <span className="text-muted-foreground line-through">₾{prices.regularPrice.toFixed(2)}</span>
          <span className="font-semibold text-emerald-600">
            {t("offer.youSave")} ₾{prices.saving.toFixed(2)} ({prices.savingPercent.toFixed(1)}%)
          </span>
        </p>
      ) : prices.regularPrice != null ? (
        <p className="text-xs text-muted-foreground">{t("offer.regularPrice")} ₾{prices.regularPrice.toFixed(2)}</p>
      ) : null}
    </div>
  );
}
