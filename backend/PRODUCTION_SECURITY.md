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

Distributor commission rate changes require the main and audit connections to identify the same MongoDB replica set and member hosts. The transaction uses the main application Mongo user, so an administrator must grant that user `insert` on `distro_audit.financial_audit_logs` if rate changes are to be enabled. Do not grant the main user `update`, `remove`, or broader audit database privileges; the dedicated audit user remains responsible for other audit reads and inserts. If the replica sets differ, the audit connection is unavailable, or the main user lacks the required permission, the rate change is rejected. Verify this configuration in a separate test environment before applying it to production.

The Python `AppendOnlyCollection` facade also rejects update/delete operations and write stages such as `$out`/`$merge`; the MongoDB role is the actual enforcement boundary if application code is bypassed.

For MongoDB Atlas, add only the backend's stable egress IP/CIDR to Network Access. Do not use `0.0.0.0/0`. `WEBHOOK_ALLOWED_IPS` is a separate inbound webhook control and must be populated with the provider's documented source CIDRs.

## Test Execution

Do not run integration tests against production credentials or a production database. The live API test modules are skipped by default because they create and change records, including orders and payment state. Run them only against an isolated test backend, isolated test Mongo database and test gateway configuration; never point them at production. Set `RUN_LIVE_API_TESTS=1` and explicitly set `REACT_APP_BACKEND_URL` to that test backend. The billing tests additionally require the test backend's `WEBHOOK_CRON_SECRET`. OTP tests also expect the test service's supervisor logs at `/var/log/supervisor/backend.*.log` and seeded accounts; the other live suites also require their expected seeded accounts and data.

Run deterministic unit/API tests first, then the live-service integration tests separately:

```powershell
python -m pytest tests/test_security.py tests/test_admin_broadcast.py tests/test_invoice_webhook.py tests/test_financial_audit.py -q -p no:cacheprovider
$env:RUN_LIVE_API_TESTS = "1"
$env:REACT_APP_BACKEND_URL = "http://localhost:8000" # isolated test backend only
python -m pytest tests/test_payments_checkout.py tests/test_payment_method.py -q -n 0 --tb=short
Remove-Item Env:\RUN_LIVE_API_TESTS
```

The repository's `pytest.ini` pins two xdist workers for the full suite because generated/live-backend tests share state; do not change its configured `addopts`. The focused integration command uses `-n 0` to avoid concurrent state changes within those selected modules. Keep HTTP calls bounded by explicit `requests`/`httpx` timeouts, use a separate test backend, and split long integration suites into smaller CI jobs with per-job timeouts rather than increasing a single global timeout indefinitely.
