import secrets
from datetime import datetime, timedelta, timezone

import asyncio
import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server

SUPPLIER = {
    "id": "supplier-1", "role": "supplier", "supplier_access_role": "global_admin",
    "business_name": "Distro", "billing_frozen": True,
    "payment_cards": [{"id": "card-1", "brand": "visa", "last4": "9087", "exp": "12/30", "sim_status": "ok"}],
}
INVOICE = {
    "id": "invoice-1", "invoice_no": "INV-1", "supplier_id": "supplier-1",
    "amount": 55.0, "currency": "GEL", "status": "pending",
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


def test_saved_card_invoice_payment_settles_and_recomputes_freeze(invoice_client):
    client, database = invoice_client

    response = client.post("/api/invoices/invoice-1/pay", json={"card_id": "card-1"})

    assert response.status_code == 200, response.text
    invoice = response.json()["invoice"]
    assert invoice["status"] == "paid"
    assert invoice["effective_status"] == "paid"
    assert invoice["paid_via"] == "saved_card"
    assert invoice["paid_amount"] == 55.0
    assert invoice["paid_currency"] == "GEL"
    assert invoice["paid_card_last4"] == "9087"
    assert invoice["paid_at"]
    assert "card_payment_processing" not in invoice
    supplier = asyncio.run(database.users.find_one({"id": "supplier-1"}))
    assert supplier["billing_frozen"] is False


def test_declined_saved_card_keeps_invoice_unpaid_and_releases_claim(invoice_client):
    client, database = invoice_client
    asyncio.run(database.users.update_one(
        {"id": "supplier-1"},
        {"$set": {"payment_cards.0.sim_status": "charge_decline"}},
    ))

    response = client.post("/api/invoices/invoice-1/pay", json={"card_id": "card-1"})

    assert response.status_code == 402
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "pending"
    assert invoice["last_card_payment_status"] == "declined"
    assert "card_payment_processing" not in invoice


def test_invoice_card_payment_is_supplier_scoped_and_requires_a_saved_card(invoice_client):
    client, database = invoice_client
    server.app.dependency_overrides[server.get_current_user] = lambda: {
        "id": "supplier-2", "role": "supplier", "supplier_access_role": "global_admin",
    }
    assert client.post("/api/invoices/invoice-1/pay", json={"card_id": "card-1"}).status_code == 404

    server.app.dependency_overrides[server.get_current_user] = lambda: SUPPLIER
    assert client.post("/api/invoices/invoice-1/pay", json={"card_id": "missing-card"}).status_code == 404


def test_paid_invoice_cannot_be_charged_twice(invoice_client):
    client, database = invoice_client
    asyncio.run(database.invoices.update_one({"id": "invoice-1"}, {"$set": {"status": "paid"}}))

    response = client.post("/api/invoices/invoice-1/pay", json={"card_id": "card-1"})

    assert response.status_code == 409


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


def test_auto_debit_skips_invoice_claimed_by_manual_payment(invoice_client):
    _client, database = invoice_client
    asyncio.run(database.users.update_one({"id": "supplier-1"}, {"$set": {"card_verified": True}}))
    asyncio.run(database.invoices.update_one({"id": "invoice-1"}, {"$set": {
        "due_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        "card_payment_processing": True,
        "card_payment_attempt_id": "manual-attempt",
        "card_payment_started_at": datetime.now(timezone.utc).isoformat(),
    }}))

    charged = asyncio.run(server.do_auto_debit())

    assert charged == []
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "pending"
    assert invoice["card_payment_attempt_id"] == "manual-attempt"


def test_auto_debit_still_settles_due_invoice_and_recomputes_freeze(invoice_client):
    _client, database = invoice_client
    asyncio.run(database.users.update_one({"id": "supplier-1"}, {"$set": {"card_verified": True}}))
    asyncio.run(database.invoices.update_one({"id": "invoice-1"}, {"$set": {
        "due_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
    }}))

    charged = asyncio.run(server.do_auto_debit())

    assert charged == ["INV-1"]
    invoice = asyncio.run(database.invoices.find_one({"id": "invoice-1"}))
    assert invoice["status"] == "paid"
    assert invoice["auto_debited"] is True
    assert invoice["paid_via"] == "auto_debit"
    supplier = asyncio.run(database.users.find_one({"id": "supplier-1"}))
    assert supplier["billing_frozen"] is False


def test_invoice_pdf_is_downloadable_attachment_with_pdf_payload(invoice_client):
    client, _database = invoice_client

    response = client.get("/api/invoices/invoice-1/pdf")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert "attachment; filename=\"INV-1.pdf\"" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF")
    assert b"/FontFile2" in response.content
