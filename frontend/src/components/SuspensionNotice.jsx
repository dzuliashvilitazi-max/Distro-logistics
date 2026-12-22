export function DistributorOrderControl({ suspended, children }) {
  if (suspended) {
    return <p role="status" className="mt-3 text-center text-sm font-semibold text-rose-500">შეჩერებულია</p>;
  }
  return children;
}

export function SupplierSuspensionBanner({ suspended }) {
  if (!suspended) return null;
  return <div role="alert" data-testid="supplier-suspended-banner" className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-4 text-sm text-rose-500">
    თქვენი ანგარიში დროებით შეზღუდულია დავალიანების გამო. შეკვეთების მიღება განახლდება დავალიანების სრულად დაფარვის შემდეგ.
  </div>;
}
