# Distro Logistics — PRD

## Original Problem Statement
B2B Distribution & Logistics web app. Three roles — Supplier/Distributor, Retailer/Store Owner, Admin. Retailer: catalog with filters, bulk orders with MOQ + tier pricing, cart & checkout (payment method), order history. Supplier: inventory with tier pricing, order management, revenue analytics. Admin: user management, approvals, analytics, platform settings. Shared: polling notifications, in-app messaging, profiles. Dark/light, responsive, GEL/₾ currency, EN/KA/RU localization.

## Architecture
- Backend: FastAPI + MongoDB (motor). JWT Bearer auth (bcrypt). All routes under /api. Auto-seeds on startup when empty.
- Frontend: Vite + React 19 + Tailwind v4 + shadcn/ui. Context: Auth, Theme, Cart, I18n. Recharts, framer-motion. Polling (6s) for notifications.
- Roles via require_role + ownership scoping.
- New backend modules: email_service.py (Emergent managed Resend), invoices.py (reportlab PDF), billing logic in server.py.
- Scheduling: .emergent/crons.yml (monthly-invoices on 1st 05:00 UTC; billing-check daily 06:00 Asia/Tbilisi).

## User Personas
- Retailer: browses catalog, places bulk orders, tracks deliveries.
- Supplier: manages inventory, fulfills orders, pays monthly platform commission.
- Admin / finance Super-Admin: approvals, users, platform GMV, and full commission/financial oversight.

## Core Requirements (static)
- JWT auth with role selection; supplier starts pending.
- Tier pricing + MOQ; order lifecycle Pending → Processing → In Transit → Delivered (+ Cancelled).
- GEL/₾ currency; EN/KA/RU localization; dark/light.
- Configurable platform service fee/commission (percent/fixed; payer supplier/retailer/split).
- Commission billing always accrues to the SUPPLIER for every delivered order.

## Implemented
### v1 MVP (2026-06)
- Auth, demo accounts; Retailer catalog/cart/checkout/orders; Supplier dashboard/inventory/orders; Admin overview/users/orders/settings; messaging; notifications; profiles. 37/37 backend tests.
### Payments, currency, localization, registration (2026-06)
- Checkout payment methods (cash/card/consignment) persisted on orders. GEL/₾ everywhere. Full EN/KA/RU i18n. Retailer ID/establishment/card; Supplier ID/bank/IBAN/city; Admin fee settings, categories, city filter.
### Automated Commission Billing & Financial Management (2026-06) — NEW, tested 18/18
- **Accrual**: order advancing to Delivered sets delivered_at + commission_amount (= 5% service_fee); always billed to supplier.
- **Monthly invoices**: do_generate_invoices() builds one invoice per supplier per prior month from delivered, not-yet-invoiced orders; idempotent per (supplier, period). Invoice includes issuer legal name/tax ID/IBAN, supplier tax ID, itemized orders, GEL total, issue/due dates (5-day term), official PDF (reportlab).
- **Email**: invoice + overdue reminder emails via Emergent managed Resend (try_send_email, non-raising). Links point to app only; guardrail gate enforced.
- **Supplier "Invoices & Billing"** (/supplier/invoices): invoice table, status badges, PDF download, frozen banner.
- **Super-Admin "Financials & Commission Tracker"** (/admin/financials): totals (outstanding/accrued/collected); per-supplier ledger (month sales, accrued, outstanding, collected, frozen badge); invoices with green=Paid/yellow=Pending/red=Overdue; Mark Paid, Send Reminder, PDF, Generate Invoices Now.
- **Mark-as-paid** reconciliation → recomputes/clears supplier freeze.
- **Account freeze**: overdue invoice freezes supplier — retailers cannot place orders to them (403) and the supplier cannot advance/accept orders (403) until marked paid.
- **Crons**: generate-invoices (monthly) + billing-check (daily: mark overdue, freeze, email reminders). Bearer WEBHOOK_CRON_SECRET, 401 without.
- **Admin issuer settings** in Admin Settings (legal name, tax ID, IBAN).

### Payments & Distributor Commission Billing (2026-06)
- **Card on file** is unavailable. The card endpoints fail closed with `CARD_ON_FILE_UNAVAILABLE`; no card-number validation, simulated token, authorization hold, or saved-card charge is performed. Legacy simulated card metadata is cleared during startup.
- **Hosted checkout** uses TBC/BOG provider responses and signed/validated callbacks. An order or invoice is not marked paid based on a client redirect or a fabricated success response. The legacy `online` method that had no real provider checkout is rejected.
- **Manual transfer confirmation** by a supplier is recorded as `supplier_manual` with `bank_verified=false`; it is not represented as a bank-confirmed payment. Bank callbacks use separate provenance.
- **Online checkout** (`payment_method:"online"`): the buyer's full order amount is recorded; no platform commission is withheld or payout is created. The distributor's commission is accrued after delivery and invoiced with all other payment methods.
- **Smart invoicing**: all delivered, non-external orders accrue commission from their order-time rate snapshot, including paid-at-checkout orders. Admin financials separates sales, accrued commission, unpaid invoices and invoice payments.
- **Manual invoice payment**: distributor owners initiate hosted TBC/BOG invoice checkout. Invoice status changes only after exact amount/currency confirmation from the provider. Saved cards are never charged automatically. Overdue freezes remain enforced.

### Terms of Service & Privacy acceptance (2026-06)
- Public `/terms` and `/privacy` pages (localized headings; legal body in EN) covering B2B facilitation, distributor fulfillment, monthly commission 5-day due date, manual payment authorization, and PCI-DSS. Linked from the landing footer and the registration form.
- Registration requires a mandatory "I agree to the Terms of Service and Privacy Policy" checkbox with clickable links; Create account is disabled until checked (backend also rejects with 400 if `accept_terms` is not true).
- Consent audit recorded at signup: `terms_accepted`, `terms_accepted_at` (UTC), `terms_accepted_ip` (first X-Forwarded-For hop), `terms_version` on the user, plus an immutable record in the `terms_acceptances` collection (user_id, email, role, version, timestamp, ip, user_agent).

### Profile persistence fix + Email verification OTP (2026-06)
- **Persistence bug fixed**: `phone` was hard-coded empty on register and `category` didn't exist. Added `phone` + `category` to RegisterIn/register and `category` to ProfileIn; all registration fields (business_name, tax ID, phone, address, city, category, contact name, bank/IBAN, establishment, role) now persist and are editable in Profile without data loss.
- **Mandatory email verification (6-digit OTP)**: registration creates `email_verified=false`, stores only a hashed OTP (10-minute expiry, `db.email_otps`), and reports delivery failure instead of claiming success. OTP values are logged only in development/test environments. Login and invited-staff password reset require `email_verified=true`; missing flags do not imply verification. `/api/auth/verify-otp` and `/api/auth/resend-otp` enforce expiry, attempt limits, and resend throttling. Disposable email domains are rejected at registration.
- Phone OTP is explicitly unavailable and returns 410; no phone number is claimed as verified. Only the environment-configured primary admin is created/repaired as verified at startup. Legacy demo-account cleanup is opt-in via `PURGE_LEGACY_DEMO_ACCOUNTS=true`.

## Endpoints (billing)
- GET /api/invoices (supplier own / admin all) · GET /api/invoices/{id}/pdf
- PUT /api/admin/invoices/{id}/paid · POST /api/admin/invoices/{id}/remind · POST /api/admin/invoices/generate
- GET /api/admin/financials
- POST /api/cron/generate-invoices · POST /api/cron/billing-check (Bearer WEBHOOK_CRON_SECRET)

## Backlog
- P1: Reject ad-hoc generation for current (open) month in admin generate endpoint.
- P2: Admin audit log + rate-limit on reminder sends.
- P2: Extract billing section from server.py into billing.py (server.py ~788 lines).
- P2: Atomic/transactional stock decrement; saved delivery addresses; CSV export.
- P2: Explicit CORS origins + credentials for prod.

## Notes
- Demo billing state: Metro=Paid, Apex=Pending, SnackNation=Overdue+Frozen, Coastal=none.
- No real payment processor; card fields are data/UI only (no vaulting).
