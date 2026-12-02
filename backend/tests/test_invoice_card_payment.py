import secrets
from datetime import datetime, timedelta, timezone

import asyncio
import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server

REAL_NOTIFY = server.notify

SUPPLIER = {
    "id": "supplier-1", "role": "supplier", "supplier_access_role": "global_admin",
    "business_name": "Distro", "billing_frozen": True,
    "payment_cards": [{"id": "card-1", "brand": "visa", "last4": "9087", "exp": "12/30", "sim_status": "ok"}],
}
INVOICE = {
    "id": "invoice-1", "invoice_no": "INV-1", "supplier_id": "supplier-1",
    "amount": 55.0, "currency": "GEL", "status": "pending",
    "payment_reference": "REF-INV-1",
    "due_date": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat(),
    "created_at": datetime.now(timezone.utc).isoformat(),
}


def _luhn_valid(number):
    digits = [int(value) for value in number]
    checksum = 0
    parity = len(digits) % 2
    for index, digit in enumerate(digits):
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


def _generated_card_number():
    prefix = "4" + "".join(str(secrets.randbelow(10)) for _ in range(14))
    return next(prefix + str(check_digit) for check_digit in range(10) if _luhn_valid(prefix + str(check_digit)))


@pytest.fixture
def invoice_client(monkeypatch):
    database = AsyncMongoMockClient()["invoice_card_payment_test"]
    asyncio.run(database.users.insert_one(dict(SUPPLIER)))
    asyncio.run(database.invoices.insert_one(dict(INVOICE)))
    monkeypatch.setattr(server, "db", database)
    monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
    monkeypatch.setattr(server, "log_financial_event", lambda *_args, **_kwargs: asyncio.sleep(0))
    server.app.dependency_overrides[server.get_current_user] = lambda: SUPPLIER
    yield TestClient(server.app), database
    server.app.dependency_overrides.pop(server.get_current_user, None)


@pytest.mark.parametrize("gateway", ["tbc", "bog"])
def test_invoice_payment_waits_for_bank_confirmation(invoice_client, monkeypatch, gateway):
    client, database = invoice_client
    async def get_settings():
        return {"fee_type": "percent", "fee_value": 3, "fee_payer": "supplier", "payment_provider": gateway}

    async def create_tbc(payment_id, _amount, _return_url, _user_ip):
        return "provider-pay-1", {"status": "Created", "links": [{"rel": "approval_url", "uri": "https://bank.example/pay"}]}

    async def create_bog(payment_id, _amount, _return_url, _callback, _items):
        return "provider-pay-1", {"_links": {"redirect": {"href": "https://bank.example/pay"}}}

    monkeypatch.setenv("APP_BASE_URL", "https://distro.example")
    monkeypatch.setattr(server, "get_settings", get_settings)
    monkeypatch.setattr(server, "gateway_credentials", lambda *_args: {})
    monkeypatch.setattr(server, "validate_tbc_configuration", lambda: None)
    monkeypatch.setattr(server, "validate_bog_configuration", lambda: None)
    monkeypatch.setattr(server, "create_tbc_payment", create_tbc)
    monkeypatch.setattr(server, "create_bog_order", create_bog)
    monkeypatch.setattr(server, "bog_callback_url", lambda: "https://distro.example/api/payments/bog/callback")

    response = client.post("/api/invoices/invoice-1/pay", json={"gateway": gateway})

    assert response.status_code == 200, response.text
    assert response.json()["redirect_url"] == "https://bank.example/pay"
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "pending"
    payment = asyncio.run(database.bank_payments.find_one({"id": response.json()["payment_id"]}))
    assert payment["invoice_id"] == "invoice-1"

    provider_payment = {
        "payId": "provider-pay-1", "merchantPaymentId": payment["id"],
        "amount": 55.0, "currency": "GEL", "status": "Succeeded", "_provider_status": "Succeeded",
    }
    with pytest.raises(server.HTTPException) as mismatch:
        asyncio.run(server._apply_bank_payment_result(payment, {**provider_payment, "amount": 54.99}))
    assert mismatch.value.status_code == 400
    assert asyncio.run(database.invoices.find_one({"id": "invoice-1"}))["status"] == "pending"
    assert asyncio.run(server._apply_bank_payment_result(payment, {**provider_payment, "status": "Pending", "_provider_status": "Pending"})) == "Pending"
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "pending"

    assert asyncio.run(server._apply_bank_payment_result(payment, provider_payment)) == "Succeeded"
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "paid"
    assert invoice["paid_via"] == f"{gateway}_checkout"
    assert invoice["paid_amount"] == 55.0
    assert invoice["paid_currency"] == "GEL"
    assert invoice["payment_reference"] == "REF-INV-1"
    assert invoice["bank_transaction_id"] == "provider-pay-1"
    assert invoice["paid_at"]
    assert "invoice_payment_processing" not in invoice
    supplier = asyncio.run(database.users.find_one({"id": "supplier-1"}))
    assert supplier["billing_frozen"] is False


def test_unconfigured_bank_checkout_keeps_invoice_unpaid_and_releases_claim(invoice_client, monkeypatch):
    client, database = invoice_client

    def missing_credentials():
        raise server.TBCGatewayError("TBC is unavailable")

    monkeypatch.setenv("APP_BASE_URL", "https://distro.example")
    monkeypatch.setattr(server, "gateway_credentials", lambda *_args: None)
    monkeypatch.setattr(server, "validate_tbc_configuration", missing_credentials)
    response = client.post("/api/invoices/invoice-1/pay", json={"gateway": "tbc"})

    assert response.status_code == 502
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "pending"
    assert "invoice_payment_processing" not in invoice
    assert asyncio.run(database.bank_payments.count_documents({})) == 0


def test_invoice_bank_payment_is_supplier_scoped(invoice_client):
    client, database = invoice_client
    server.app.dependency_overrides[server.get_current_user] = lambda: {
        "id": "supplier-2", "role": "supplier", "supplier_access_role": "global_admin",
    }
    assert client.post("/api/invoices/invoice-1/pay", json={"gateway": "tbc"}).status_code == 404

    server.app.dependency_overrides[server.get_current_user] = lambda: SUPPLIER
    assert client.post("/api/invoices/invoice-1/pay", json={"gateway": "unsupported"}).status_code == 422


def test_paid_invoice_cannot_be_charged_twice(invoice_client):
    client, database = invoice_client
    asyncio.run(database.invoices.update_one({"id": "invoice-1"}, {"$set": {"status": "paid"}}))

    response = client.post("/api/invoices/invoice-1/pay", json={"gateway": "tbc"})

    assert response.status_code == 409


def test_admin_cannot_mark_invoice_paid_without_confirmation(invoice_client):
    client, database = invoice_client
    server.app.dependency_overrides[server.get_current_user] = lambda: {"id": "admin-1", "role": "admin"}

    response = client.put("/api/admin/invoices/invoice-1/paid")

    assert response.status_code == 409
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "pending"


def test_card_validation_decline_returns_payment_error(invoice_client, monkeypatch):
    client, _database = invoice_client

    def decline_hold(*_args):
        raise server.CardError("Card was declined")

    monkeypatch.setattr(server, "simulate_hold", decline_hold)
    response = client.post("/api/payments/cards", json={
        "number": _generated_card_number(), "exp": "12/30", "cvc": "123", "name": "Account holder",
    })

    assert response.status_code == 402
    assert response.json()["detail"].startswith("Card validation failed")


def test_billing_check_never_charges_saved_card_automatically(invoice_client):
    client, database = invoice_client
    asyncio.run(database.invoices.update_one({"id": "invoice-1"}, {"$set": {
        "due_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
    }}))
    asyncio.run(server.do_billing_check())

    assert not hasattr(server, "do_auto_debit")
    assert client.post("/api/cron/auto-debit").status_code == 404
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "pending"
    supplier = asyncio.run(database.users.find_one({"id": "supplier-1"}))
    assert supplier["billing_frozen"] is True


def test_unpaid_invoice_pushes_one_card_reminder_when_no_card_is_saved(invoice_client, monkeypatch):
    _client, database = invoice_client
    scheduled_pushes = []
    asyncio.run(database.users.update_one(
        {"id": "supplier-1"}, {"$unset": {"payment_cards": "", "card_verified": ""}},
    ))
    monkeypatch.setattr(server, "notify", REAL_NOTIFY)
    monkeypatch.setattr(server.web_push, "schedule", lambda _db, notification: scheduled_pushes.append(notification))

    asyncio.run(server.do_billing_check())
    asyncio.run(server.do_billing_check())

    assert len(scheduled_pushes) == 1
    assert scheduled_pushes[0]["id"] == "invoice-card-reminder-invoice-1"
    assert scheduled_pushes[0]["invoice_id"] == "invoice-1"
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["card_reminder_sent"] is True


def test_invoice_pdf_is_downloadable_attachment_with_pdf_payload(invoice_client):
    client, _database = invoice_client

    response = client.get("/api/invoices/invoice-1/pdf")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert "attachment; filename=\"INV-1.pdf\"" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF")
    assert b"/FontFile2" in response.content


def test_supplier_billing_summary_includes_all_payment_methods_and_invoice_history(invoice_client):
    client, database = invoice_client
    now = datetime.now(timezone.utc).isoformat()
    asyncio.run(database.orders.insert_many([
        {"id": "cash-order", "supplier_id": "supplier-1", "status": "Delivered",
         "payment_method": "cash", "total": 100, "service_fee": 3, "delivered_at": now,
         "items": []},
        {"id": "card-order", "supplier_id": "supplier-1", "status": "Delivered",
         "payment_method": "tbc", "paid_at_checkout": True, "total": 200,
         "service_fee": 6, "delivered_at": now, "items": []},
        {"id": "transfer-order", "supplier_id": "supplier-1", "status": "Delivered",
         "payment_method": "bank_transfer", "total": 50, "service_fee": 1.5,
         "delivered_at": now, "items": []},
    ]))
    asyncio.run(database.invoices.insert_one({
        "id": "paid-invoice", "supplier_id": "supplier-1", "amount": 20, "status": "paid",
    }))

    response = client.get("/api/supplier/billing/summary")

    assert response.status_code == 200, response.text
    summary = response.json()
    assert summary["current_period_sales"] == 350.0
    assert summary["accrued_commission"] == 10.5
    assert summary["unpaid_invoice_total"] == 55.0
    assert summary["payable_total"] == 65.5
    assert summary["paid_commission_total"] == 20.0
    assert summary["unpaid_invoice_count"] == 1
    assert summary["paid_invoice_count"] == 1
