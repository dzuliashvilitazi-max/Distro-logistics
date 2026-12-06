# frontend (fastapi-vite-shadcn)

React 19 + JavaScript on **Vite**, Tailwind CSS **v4** via `@tailwindcss/vite` (theme tokens live in
`src/index.css` under `@theme`; there is no `tailwind.config.js`/`postcss.config.js`), shadcn/ui (Radix),
react-router-dom, axios, TanStack Query (`QueryClientProvider` mounted in `src/index.js`, client in
`src/lib/queryClient.js`).

Same conventions as the classic `shadcn` (fastapi_react_mongo_shadcn) template: JSX lives in `.js` files (`src/index.js`,
`src/App.js`), the `@/*` alias maps to `src/*`, and the frontend reads
`process.env.REACT_APP_BACKEND_URL` from `frontend/.env` (Vite inlines every `REACT_APP_*` key
at build time via `vite.config.mjs`).

## Scripts

- `yarn start` / `yarn dev` — Vite dev server on port 3000 (supervisor runs `yarn start`)
- `yarn build` — production bundle into `build/`
- `yarn preview` — serve the production bundle locally

Hot reload is Vite HMR; restart the `frontend` supervisor program only after changing `.env`
or `vite.config.mjs`, or after installing dependencies (`yarn add`, never npm).

## Admin order search

The admin orders page searches all orders on the server, including older pages. Search and filters
can be combined and cleared together; order dates use the Asia/Tbilisi calendar, with both custom
range endpoints included. Payment filters use the existing order balance and legacy payment fields.
Store and distributor options come from order history, including accounts no longer present.

## Delivery route traffic and driver links

Set `VITE_GOOGLE_MAPS_API_KEY` in the frontend environment and enable the Google Maps JavaScript API
and Directions API (Legacy) to show the live traffic layer and calculate traffic-aware routes. Restrict
the key to the deployed frontend referrers and the required APIs. Without this key or when Google
traffic routing is unavailable, route planning falls back to the existing OpenStreetMap/OSRM route.

Suppliers can schedule and assign saved routes from `/supplier/routes` or the weekly/daily calendar
on `/supplier/drivers`. Each dispatch creates a private, 30-day driver link; generating a new link
rotates the previous one, and deleting the saved route revokes it. Links open the mobile driver
view at `/m/driver-route?token=...` (the older `/driver/routes/:token` path remains supported).
Share links should only be sent to the assigned driver.
Driver profiles include a vehicle plate, active status, and working weekdays; calendar assignment
automatically selects an active driver scheduled for the chosen weekday.

The daily driver calendar can add manual external deliveries and optimize them together with selected
platform orders. Re-optimizing a driver's scheduled day combines its active stops into one route;
external orders retain their external marker and remain excluded from platform financial reporting.

## Store credit and payment tracking

Stores can review distributor balances, payment due dates, invoices, and transaction statements at
`/store/finance`. Distributors configure credit limits and 7-, 14-, or 30-day terms per store and
record cash or bank-transfer payments at `/supplier/finance`. Delivered-order due dates are based on
the saved terms; older orders without saved terms use a 14-day default. Consignment checkout is
checked against a configured credit limit. Confirmed online checkout payments are recorded
automatically, and order invoice PDFs are available after delivery.
Order invoices render in Georgian with an embedded Noto Sans Georgian font, issuer and buyer details,
GEL totals, payment dates, bank information, and signature fields. Supplier profiles can mark VAT
registration; registered suppliers' agreed order totals are treated as VAT-inclusive and the 18% VAT
component is shown without changing the payable total. These platform-generated PDFs are transaction
documents, not electronically registered Revenue Service tax invoices.

The backend runs the idempotent MongoDB data migration in `backend/migrations/store_finance.py` on
application startup. It backfills existing orders with payment balances and payment-ledger entries;
the migration does not require manual SQL changes.

## Platform commission settings

The admin financial page supports an optional distributor-specific percentage. A blank rate uses
the platform-wide rate; changes apply only to new orders, which retain their rate snapshot.
Before generating platform commission invoices, an admin must enter and save the actual issuer
name, tax ID and valid Georgian IBAN in admin settings. Existing invoice snapshots are not changed.
Automatic generation uses the previous billing month. Manual generation for a distributor includes
all delivered, uninvoiced orders. Invoice creation requires MongoDB transactions (replica set or
Atlas). Partial commission-invoice payments are not yet supported.

The supplier billing summary excludes invoiced or settled orders from accrued commission, so an
invoice is not counted again in the payable total. Critical invoice-number and commission-ledger
and notification ID unique indexes must be created successfully before the backend starts.

Invoice email attempts use a unique event claim and a provider idempotency key. A failed or
interrupted attempt may have reached the provider, so it is not retried automatically; an operator
must verify delivery with the provider. Email and reminders for invoices created before this guard
are blocked because their delivery history may be incomplete.

The current implementation does not support invoice generation on standalone MongoDB. Distributor
commission rate changes and their audit entry require a MongoDB transaction. If `MONGO_AUDIT_URL`
configures a separate audit database, both connections must identify the same replica set and member
hosts; the main MongoDB identity must also have permission to insert into that audit collection.
Grant it only the required audit access. Different replica sets, sharded deployments without a
verifiable replica-set identity, unavailable audit connections, or insufficient permissions block
the change with an error; no unaudited rate change is committed. A transaction commit can have an
uncertain outcome after a connection failure; refresh the rate and audit log before retrying.
Do not deploy these financial changes until the remaining limitations are addressed and real email
delivery has been verified.
New commission invoices store lines separately in `invoice_line_items`. Administrators and the
owning distributor can read `GET /api/invoices/{id}/lines?limit=100&skip=0`, which returns
`items`, `total`, `limit` and `skip` (limit 1–200). Legacy invoices with embedded lines remain
readable through the same endpoint. Invoice headers returned by the invoice list do not include
`line_items`, including for legacy invoices; clients needing details must use the paginated endpoint.
Invoice generation rejects with HTTP 413 before writing an invoice if there are more than 500
eligible orders or 500 pending credits, if their combined BSON source documents exceed 8 MiB,
or if the resulting invoice exceeds 500 lines or 1 MiB of BSON line details. Commission-invoice
PDFs and full invoice emails also reject invoices above the 500-line or 1 MiB line-detail limit;
the paginated lines endpoint remains available. Legacy embedded invoices are fetched as a single
MongoDB document before their rendering limit is checked. These are per-invoice bounds, not a
guarantee under arbitrary concurrent requests or unusually large non-line fields; production
capacity and request concurrency still require monitoring and limits.
During bulk generation, invoices committed before a later supplier hits a limit remain committed;
the request reports an error and must not be blindly retried without checking existing invoices.
When a bank checkout request times out, stock is retained and the backend attempts to store a
checkout reconciliation record. Database failures return an error with the checkout reference. If
the record exists but order storage fails, its `orders_state` remains `pending`; replaying the
same operation is idempotent. If the database is unavailable before the record is stored, the
reservation may still be untracked. Automatic recovery, bank reconciliation, real-bank timeout
testing and real email delivery testing are not yet available.

To run the opt-in real-MongoDB integration test from the backend directory, set
`FINANCE_REAL_MONGO_TESTS=1` and run `python -m pytest -n 0 tests/test_finance_real_mongodb.py`.
It creates isolated, randomly named databases on the configured MongoDB server and removes their
test collections afterward; it does not send email or contact a bank.

## Store branches, POS sync, pricing, and analytics

Retailers land on `/store` and can manage branch addresses at `/store/branches`. The active branch
is selected in the top bar; checkout, order history, finance, and the price calculator use that
branch, while `/store/analytics` compares all branches. Existing store orders are assigned to the
migrated main branch.

The My Distributors catalog uses the active branch's serving warehouse. Stock below 50 units is
shown as low; missing stock is unknown and cannot be ordered. The catalog refreshes every 30
seconds and before adding an item. Checkout rechecks stock and atomically reserves each line;
availability can therefore change between viewing a product and placing an order.

`/store/integrations` creates per-retailer bearer tokens; tokens are stored as hashes and shown only
when created or rotated. Connected POS clients pull delivered purchases from
`GET /api/store/integrations/orders` and push sales batches to
`POST /api/store/integrations/sales`. A sale item must identify a product previously purchased and
delivered to that branch. The order feed returns up to 1,000 records; while `has_more` is true,
request the next page with both `next_updated_since` and `next_id`. Sale IDs are idempotent. These
REST endpoints provide the sync contract; an adapter/job in the POS or ERP is required to call them.

Branch P&L uses synced POS retail revenue, purchase cost matched from delivered order lines, and
manually entered branch operating expenses. Price advice uses a 25% gross-margin baseline unless
at least three other POS-connected retailers provide an anonymized product benchmark; it is an
estimate, not tax/accounting advice. No competitor price is disclosed for fewer than three other
retailers.

Visual edits: the packaged `@emergentbase/visual-edits` plugin tags `.jsx`/`.tsx`; because this
template keeps JSX in `.js`, `vite.config.mjs` stamps the same `x-*` metadata on `src/**/*.js`
before compiling the JSX (dev server only; `DISABLE_VISUAL_EDITS=true` turns it off).
