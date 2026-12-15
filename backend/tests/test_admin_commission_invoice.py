import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from mongomock_motor import AsyncMongoMockClient

import server


@pytest.fixture
def invoice_db(monkeypatch):
    database = AsyncMongoMockClient()["admin_commission_invoice"]
    monkeypatch.setattr(server, "db", database)

    @asynccontextmanager
    async def mock_transaction():
        yield None

    async def settings():
        return {"issuer_confirmed": True, "issuer_name": "Test issuer",
                "issuer_tax_id": "test-tax-id", "issuer_iban": "GE01ZZ0000000000000000"}

    async def notify(*args, **kwargs):
        return None

    monkeypatch.setattr(server, "_billing_transaction", mock_transaction)
    monkeypatch.setattr(server, "get_settings", settings)
    monkeypatch.setattr(server, "notify", notify)
    asyncio.run(database.users.insert_many([
        {"id": "supplier-1", "role": "supplier", "business_name": "Supplier", "email": ""},
        {"id": "supplier-2", "role": "supplier", "business_name": "Other", "email": ""},
    ]))
    return database


def test_manual_invoice_includes_uninvoiced_history_and_does_not_duplicate(invoice_db):
    database = invoice_db
    asyncio.run(database.orders.insert_many([
        {"id": "old", "order_no": "ORD-OLD", "supplier_id": "supplier-1", "status": "Delivered",
         "total": 100, "service_fee": 3, "delivered_at": "2020-01-01T00:00:00+00:00", "items": []},
        {"id": "recent", "order_no": "ORD-NEW", "supplier_id": "supplier-1", "status": "Delivered",
         "total": 200, "service_fee": 6, "delivered_at": "2026-12-01T00:00:00+00:00", "items": []},
        {"id": "already", "order_no": "ORD-EXISTING", "supplier_id": "supplier-1", "status": "Delivered",
         "total": 100, "service_fee": 3, "invoice_id": "previous", "items": []},
        {"id": "other", "order_no": "ORD-OTHER", "supplier_id": "supplier-2", "status": "Delivered",
         "total": 100, "service_fee": 3, "items": []},
    ]))
    created = asyncio.run(server.do_generate_invoices(supplier_id="supplier-1"))
    assert len(created) == 1
    invoice = asyncio.run(database.invoices.find_one({"invoice_no": created[0]}))
    assert invoice["amount"] == 9
    lines = asyncio.run(database.invoice_line_items.find({"invoice_id": invoice["id"]}).to_list(None))
    assert {line["order_no"] for line in lines} == {"ORD-OLD", "ORD-NEW"}
    assert invoice["payment_reference"] == invoice["id"]
    assert asyncio.run(database.orders.count_documents({"invoice_id": invoice["id"]})) == 2
    assert asyncio.run(database.commission_ledger.count_documents({"invoice_id": invoice["id"]})) == 2
    assert asyncio.run(server.do_generate_invoices(supplier_id="supplier-1")) == []
    assert asyncio.run(database.invoices.count_documents({})) == 1
    assert asyncio.run(database.orders.find_one({"id": "other"})).get("invoice_id") is None


def test_manual_invoice_requires_existing_supplier(invoice_db):
    with pytest.raises(server.HTTPException) as error:
        asyncio.run(server.do_generate_invoices(supplier_id="missing"))
    assert error.value.status_code == 404


def test_manual_invoice_does_not_prevent_later_monthly_invoice(invoice_db):
    database = invoice_db
    delivered_at = datetime.now(timezone.utc).isoformat()
    period = datetime.now(server.moneylib.PLATFORM_TZ).strftime("%Y-%m")
    asyncio.run(database.orders.insert_one({
        "id": "first", "order_no": "ORD-FIRST", "supplier_id": "supplier-1",
        "status": "Delivered", "total": 100, "service_fee": 3, "delivered_at": delivered_at, "items": [],
    }))
    assert len(asyncio.run(server.do_generate_invoices(supplier_id="supplier-1"))) == 1
    asyncio.run(database.orders.insert_one({
        "id": "second", "order_no": "ORD-SECOND", "supplier_id": "supplier-1",
        "status": "Delivered", "total": 100, "service_fee": 3, "delivered_at": delivered_at, "items": [],
    }))
    assert len(asyncio.run(server.do_generate_invoices(period))) == 1
    assert asyncio.run(database.invoices.count_documents({"supplier_id": "supplier-1"})) == 2


def test_invoice_email_contains_pdf_and_records_delivery(invoice_db, monkeypatch):
    database = invoice_db
    captured = {}

    async def send_email(**kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(server, "try_send_email", send_email)
    monkeypatch.setattr(server, "invoice_email_html", lambda invoice: "<p>Invoice</p>")
    monkeypatch.setattr(server, "audit_db", None)
    asyncio.run(database.users.update_one({"id": "supplier-1"}, {"$set": {"email": "supplier@example.test"}}))
    asyncio.run(database.invoices.insert_one({
        "id": "invoice-1", "invoice_no": "INV-TEST", "supplier_id": "supplier-1",
        "supplier_name": "Supplier", "status": "pending", "amount": 3,
        "issuer_name": "Test issuer", "issuer_tax_id": "test-tax-id",
        "issuer_iban": "GE01ZZ0000000000000000", "line_items": [],
        "email_guard_version": 1, "invoice_email_status": "pending",
    }))
    result = asyncio.run(server.resend_commission_invoice("invoice-1", {"id": "admin"}))
    assert result["sent"] is True
    assert captured["attachments"][0]["content"].startswith(b"%PDF")
    assert captured["attachments"][0]["filename"] == "INV-TEST.pdf"
    assert asyncio.run(database.invoices.find_one({"id": "invoice-1"}))["invoice_email_status"] == "sent"
    assert asyncio.run(database.financial_audit_logs.count_documents({"action": "invoice_sent"})) == 1
