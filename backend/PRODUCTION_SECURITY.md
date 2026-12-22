# Production Security Setup

## Required Environment

Set `APP_ENV=production`. Startup validates these settings and fails before serving requests when they are missing or invalid:

- `MONGO_URL`, `DB_NAME`, and `MONGO_TLS=true`
- `CORS_ORIGINS` as a comma-separated list of explicit HTTPS origins and `APP_BASE_URL` as the public HTTPS frontend origin
- `MONGO_AUDIT_URL` and `AUDIT_DB_NAME` for the isolated audit database
- `FIELD_ENCRYPTION_KEY`, a URL-safe base64-encoded 32-byte AES-256 key
- `RESEND_API_KEY` for transactional email delivery and `EMAIL_FROM` set to a sender on the verified domain, such as `Distro Logistics <onboarding@distrologistics.ge>`.
- `WEBHOOK_ALLOWED_IPS`, a comma-separated list of canonical CIDR ranges. Do not use `0.0.0.0/0` or `::/0`.
- `BANK_WEBHOOK_SECRET` and `INVOICE_WEBHOOK_SECRET`, each at least 32 bytes
- `VAPID_PUBLIC_KEY` and `VAPID_PRIVATE_KEY` as the matching, permanent Web Push key pair; keep both unchanged across deploys. The backend validates the pair at startup and serves the matching public key to the frontend.
- `VAPID_CLAIM_EMAIL` (or `VAPID_SUBJECT`) for the Web Push sender identity.
- `JWT_SECRET`, at least 32 bytes

For a deployment previously using the MongoDB `push_config` fallback, copy that deployment's existing VAPID pair into the secret manager before enabling this production check. Do not generate a replacement pair: existing browser subscriptions are bound to the original public key.

## MongoDB Transactions and Account Email

The main `MONGO_URL` must point to a MongoDB replica set or a supported sharded cluster with sessions and transactions enabled; a standalone server is not sufficient. Account status, in-app notification, activity, and email-outbox writes commit together. Profile changes, account deletion, platform settings, individual commission changes, and product creation also require transactions. If a transaction cannot be committed, these changes fail closed rather than falling back to separate writes. Product category resolution and external image processing occur outside the product transaction. Confirm the application database user can create the required indexes and perform transactional reads and writes in an isolated environment before deployment.

Distributor order creation and acceptance also require transactions so they cannot race a suspension. Bank checkout reservations include a reconciliation record in that transaction; investigate records left in `awaiting_bank_confirmation` after a timeout or interrupted checkout before releasing stock. The billing scheduler must remain enabled (`BILLING_SCHEDULER` other than `0`): it checks distributor invoice suspensions every minute and retries notification delivery. Confirmed invoice payments trigger an immediate status check. Automatically suspended accounts reactivate only when their overdue invoices are paid; manual suspensions require an administrator to reactivate them.

Commission, credit-term, and order-payment audit writes have the additional same-replica-set and permission requirements described below. Keep `MONGO_AUDIT_URL` and `AUDIT_DB_NAME` configured in production. Check cluster topology with a read-only `hello` command; this establishes server capability, not application permissions or a successful production transaction. Never use production data for integration tests.

Status emails are stored in `account_email_outbox` in the same transaction as the account change. Every backend instance runs a leased worker; the event's stable Resend idempotency key is reused across retries. Configure `RESEND_API_KEY` and `EMAIL_FROM` using a verified Resend sender domain; `EMAIL_FROM_NAME`, `EMAIL_REPLY_TO`, and `APP_BASE_URL` are optional. Ensure backend egress can reach Resend. A successful provider response records `sent`, not proof of mailbox delivery. There are at most five attempts, with delays of 1, 5, 15, and 60 minutes. Jobs older than 23 hours fail rather than retry beyond Resend's 24-hour idempotency window. Monitor `account_email_outbox.status` for `failed` and `pending`; a stopped backend cannot process jobs. Investigate failed or expired jobs before any manual resend, since provider acceptance may have occurred before a worker crash. The Super Admin profile shows delivery status for recent status changes.

Phone OTP verification is not implemented: `/api/phone-otp` and `/api/verify-otp` return 410. Twilio is currently used only for status SMS, not proof of phone ownership. Real phone verification requires an SMS provider and verified sender, cryptographically secure short-lived codes, per-number and per-network rate limits, bounded verification attempts, binding to the authenticated user and current number, and resetting verification when the number changes. Do not infer verification from a populated phone field.

Generate a key outside the application and inject it from a KMS/secrets manager; do not commit it or put it in MongoDB:

```powershell
python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
```

Keep the encryption key stable and backed up independently of the database. The current ciphertext format is versioned (`enc:v1:`) and authenticated with AES-256-GCM. Key rotation requires a planned decrypt-and-reencrypt migration while both old and new keys are available; replacing the key in place makes existing ciphertext unreadable.

## Field Encryption

The API encrypts IBANs before storing user profiles, historical order bank snapshots, invoice issuer details, settings, and legacy platform split snapshots. Saved-card last four digits and expiration metadata are encrypted as well. Values are decrypted only for authenticated profile/admin views, invoice PDF/email, and payment workflows that require them. Startup performs an idempotent migration of legacy plaintext fields when `FIELD_ENCRYPTION_KEY` is configured. Back up the database before deploying this migration and verify the encrypted fields before removing old backups under the organization's retention policy.

Payment-card PAN and CVC are not persisted by the application. Sandbox tokens are removed from saved-card documents; production card payments should use provider-hosted tokenization.

## Append-Only MongoDB Audit Role

Use a dedicated database and MongoDB user for audit events. Create the collections as a database administrator, then create a custom role with only `find` and `insert`. Do not grant `readWrite`, `dbOwner`, update, or remove permissions on the audit database to the audit application user.

```javascript
use distro_audit

db.createCollection("financial_audit_logs")
db.createCollection("connection_audit_logs")
db.financial_audit_logs.createIndex({ at: -1 })
db.financial_audit_logs.createIndex({ status: 1, at: -1 })
db.financial_audit_logs.createIndex({ entity_id: 1 })
db.connection_audit_logs.createIndex({ at: -1 })

db.createRole({
  role: "auditAppendRead",
  privileges: [
    {
      resource: { db: "distro_audit", collection: "financial_audit_logs" },
      actions: ["find", "insert"]
    },
    {
      resource: { db: "distro_audit", collection: "connection_audit_logs" },
      actions: ["find", "insert"]
    }
  ],
  roles: []
})

db.createUser({
  user: "distro_audit_writer",
  pwd: passwordPrompt(),
  roles: [{ role: "auditAppendRead", db: "distro_audit" }]
})
```

Set `MONGO_AUDIT_URL` to this user's TLS connection string and `AUDIT_DB_NAME=distro_audit`. Before switching the app, copy existing `financial_audit_logs` and `connection_audit_logs` into this database with a one-time migration using a database administrator account, preserve document `_id` values, and verify counts.

Distributor commission rate changes, credit-term changes, and recorded order payments require the main and audit connections to identify the same MongoDB replica set and member hosts. The transaction uses the main application Mongo user, so an administrator must grant that user `insert` on `distro_audit.financial_audit_logs`. Do not grant the main user `update`, `remove`, or broader audit database privileges; the dedicated audit user remains responsible for other audit reads and inserts. If the replica sets differ, the audit connection is unavailable, or the main user lacks the required permission, these changes are rejected. Verify this configuration in a separate test environment before applying it to production.

Order payment requests require an `Idempotency-Key` of 8–128 letters, digits, underscores, hyphens, colons, or periods. Clients must reuse the same key and payload when retrying an uncertain request and use a new key for each distinct payment. The payment, audit entry, and durable replay response commit together. Existing completed idempotency records are honored while they remain available; prior failures without a completed record require manual reconciliation before retrying.

The Python `AppendOnlyCollection` facade also rejects update/delete operations and write stages such as `$out`/`$merge`; the MongoDB role is the actual enforcement boundary if application code is bypassed.

For MongoDB Atlas, add only the backend's stable egress IP/CIDR to Network Access. Do not use `0.0.0.0/0`. `WEBHOOK_ALLOWED_IPS` is a separate inbound webhook control and must be populated with the provider's documented source CIDRs.

## Test Execution

Do not run integration tests against production credentials or a production database. The live API test modules are skipped by default because they create and change records, including orders and payment state. Run them only against an isolated test backend, isolated test Mongo database and test gateway configuration; never point them at production. Set `RUN_LIVE_API_TESTS=1` and explicitly set `REACT_APP_BACKEND_URL` to that test backend. The billing tests additionally require the test backend's `WEBHOOK_CRON_SECRET`. OTP tests also expect the test service's supervisor logs at `/var/log/supervisor/backend.*.log` and seeded accounts; the other live suites also require their expected seeded accounts and data.

All backend pytest runs fail before collection unless `APP_ENV=test`, `MONGO_URL` explicitly targets a single numeric loopback address with `directConnection=true`, and `DB_NAME` is `distro_test_` followed by a fresh UUID in lowercase hexadecimal. Set `TEST_AUDIT_DISABLED=1` to prevent loading an audit URL from `backend/.env`; otherwise explicitly configure a loopback `MONGO_AUDIT_URL` and a separate `AUDIT_DB_NAME` using the same UUID naming convention. URI credentials, remote hosts, multiple hosts and unapproved connection options are rejected. An isolated local replica set is still required for transactional integration tests.

The product-import MongoDB integration test writes records and requires `PRODUCT_IMPORT_REAL_MONGO_TESTS=1`. The admin workflow requires `ADMIN_REAL_MONGO_TESTS=1` and an explicitly loopback-only `ADMIN_TEST_MONGO_URL`. Finance integration tests require `FINANCE_REAL_MONGO_TESTS=1`. Live API tests additionally require `ISOLATED_LIVE_API_CONFIRMED=1` and a numeric loopback `REACT_APP_BACKEND_URL`; the operator must separately verify that service uses the isolated database and test gateway credentials. Never forward a loopback port to a production service.

For example, after starting a disposable loopback replica set:

```powershell
$env:APP_ENV = 'test'
$env:MONGO_URL = 'mongodb://127.0.0.1:27843/?directConnection=true&replicaSet=copilot_admin_test'
$env:DB_NAME = 'distro_test_' + [guid]::NewGuid().ToString('N')
$env:TEST_AUDIT_DISABLED = '1'
$env:PRODUCT_IMPORT_REAL_MONGO_TESTS = '1'
$env:ADMIN_REAL_MONGO_TESTS = '1'
$env:ADMIN_TEST_MONGO_URL = $env:MONGO_URL
$env:FINANCE_REAL_MONGO_TESTS = '1'
python -m pytest -q
```

Run deterministic unit/API tests first, then the live-service integration tests separately:

```powershell
python -m pytest tests/test_security.py tests/test_admin_broadcast.py tests/test_invoice_webhook.py tests/test_financial_audit.py -q -p no:cacheprovider
$env:RUN_LIVE_API_TESTS = "1"
$env:ISOLATED_LIVE_API_CONFIRMED = "1"
$env:REACT_APP_BACKEND_URL = "http://127.0.0.1:8000" # isolated test backend only
python -m pytest tests/test_payments_checkout.py tests/test_payment_method.py -q -n 0 --tb=short
Remove-Item Env:\RUN_LIVE_API_TESTS
```

The repository's `pytest.ini` pins two xdist workers for the full suite because generated/live-backend tests share state; do not change its configured `addopts`. The focused integration command uses `-n 0` to avoid concurrent state changes within those selected modules. Keep HTTP calls bounded by explicit `requests`/`httpx` timeouts, use a separate test backend, and split long integration suites into smaller CI jobs with per-job timeouts rather than increasing a single global timeout indefinitely.
