const PACKAGE_SIZE_PATTERN = /\b\d+(?:[.,]\d+)?\s?(?:ml|l|cl|g|kg|mg|oz|lb|მლ|ლ|გ|გრ|კგ|მგ|ცალი|შტ)/i;

export function productPackageType(product) {
  return String(
    product?.packaging_type || product?.packagingType || product?.package_type || product?.packaging || product?.unit || "",
  ).trim();
}

export function productPackageSize(product) {
  const explicit = product?.package_size || product?.package_volume || product?.volume
    || product?.net_weight || product?.unit_size;
  if (explicit) return String(explicit).trim();
  const searchableText = [product?.unit, product?.name, product?.description].filter(Boolean).join(" ");
  return searchableText.match(PACKAGE_SIZE_PATTERN)?.[0]?.replace(/\s+/g, "") || "";
}

function categoryLabelsById(categories) {
  const labels = new Map();
  for (const category of categories) {
    if (!category || typeof category !== "object") continue;
    const id = String(category.id ?? category.category_id ?? "").trim();
    const name = String(category.name ?? "").trim();
    if (id && name) {
      labels.set(id, name);
      labels.set(id.toLocaleLowerCase(), name);
    }
  }
  return labels;
}

function resolveProductCategory(product, labelsById) {
  const category = product?.category ?? product?.categoryName ?? product?.category_name;
  if (category && typeof category === "object") {
    const name = String(category.name ?? "").trim();
    if (name) return name;
    const id = String(category.id ?? category.category_id ?? "").trim();
    return labelsById.get(id) || labelsById.get(id.toLocaleLowerCase()) || "Other";
  }
  const name = String(category ?? "").trim();
  if (name) return labelsById.get(name) || labelsById.get(name.toLocaleLowerCase()) || name;
  const id = String(product?.categoryId ?? product?.category_id ?? "").trim();
  return labelsById.get(id) || labelsById.get(id.toLocaleLowerCase()) || "Other";
}

export function productCategoryOptions(products, categories = []) {
  const labelsById = categoryLabelsById(categories);
  const groups = new Map();
  for (const product of products) {
    const label = resolveProductCategory(product, labelsById);
    const value = label.toLocaleLowerCase();
    const current = groups.get(value);
    if (current) current.count += 1;
    else groups.set(value, { value, label, count: 1 });
  }
  return [...groups.values()].sort((left, right) => left.label.localeCompare(right.label));
}

export function productFilterOptions(products) {
  return {
    packageTypes: [...new Set(products.map(productPackageType).filter(Boolean))].sort((a, b) => a.localeCompare(b)),
    packageSizes: [...new Set(products.map(productPackageSize).filter(Boolean))].sort((a, b) => a.localeCompare(b, undefined, { numeric: true })),
  };
}

export function filterAndSortProducts(products, {
  query = "", sortBy = "default", packageType = "", packageSize = "", inStockOnly = false,
  category = "", categories = [],
} = {}) {
  const normalizedQuery = query.trim().toLocaleLowerCase();
  const normalizedCategory = category.trim().toLocaleLowerCase();
  const labelsById = categoryLabelsById(categories);
  const filtered = products.filter((product) => (
    (!normalizedQuery || String(product.name || "").toLocaleLowerCase().includes(normalizedQuery))
    && (!normalizedCategory || resolveProductCategory(product, labelsById).toLocaleLowerCase() === normalizedCategory)
    && (!packageType || productPackageType(product) === packageType)
    && (!packageSize || productPackageSize(product) === packageSize)
    && (!inStockOnly || Number(product.stock) > 0)
  ));
  if (sortBy === "price_asc") filtered.sort((left, right) => Number(left.price_per_unit || 0) - Number(right.price_per_unit || 0));
  else if (sortBy === "price_desc") filtered.sort((left, right) => Number(right.price_per_unit || 0) - Number(left.price_per_unit || 0));
  return filtered;
}