import { useI18n } from "@/context/I18nContext";
import { categoryKey } from "@/lib/i18n";

export default function DistributorCategoryBadges({ categories = [], maxVisible = 3 }) {
  const { t } = useI18n();
  const normalized = [...new Set(categories.map((category) => String(category || "").trim()).filter(Boolean))];
  if (!normalized.length) return null;

  const visible = normalized.slice(0, maxVisible);
  const remaining = normalized.length - visible.length;

  return (
    <span className="mt-2 flex min-w-0 flex-wrap gap-1.5">
      {visible.map((category) => (
        <span key={category} className="inline-flex max-w-full items-center rounded-md border border-transparent bg-secondary px-2.5 py-0.5 text-left text-[10px] font-medium text-secondary-foreground whitespace-normal break-words">
          {t(categoryKey(category))}
        </span>
      ))}
      {remaining > 0 && (
        <span className="inline-flex items-center rounded-md border px-2.5 py-0.5 text-[10px] font-medium text-foreground whitespace-nowrap">
          +{remaining} {t("distributor.moreCategories")}
        </span>
      )}
    </span>
  );
}