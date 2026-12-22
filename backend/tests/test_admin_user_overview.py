import asyncio

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server


@pytest.fixture
def api(monkeypatch):
    database = AsyncMongoMockClient()["admin_user_overview"]
    monkeypatch.setattr(server, "db", database)

    async def seed():
        await database.users.insert_many([
            {"id": "admin", "role": "admin", "status": "active"},
            {"id": "supplier", "role": "supplier", "status": "active", "business_name": "Supplier"},
            {"id": "store", "role": "retailer", "status": "active", "business_name": "Store"},
        ])
        await database.settings.insert_one({"id": "platform", "fee_type": "percent", "fee_value": 5})
        await database.store_distributor_connections.insert_one({
            "id": "connection", "store_id": "store", "distributor_id": "supplier", "status": "APPROVED",
        })
        await database.credit_terms.insert_one({
            "supplier_id": "supplier", "retailer_id": "store", "credit_limit": 50, "payment_due_days": 14,
        })
        await database.products.insert_one({"id": "product", "supplier_id": "supplier", "name": "Tea"})
        await database.orders.insert_many([
            {"id": "order", "supplier_id": "supplier", "retailer_id": "store", "status": "Delivered",
             "created_at": "2026-01-02T00:00:00+00:00", "total": 100, "amount_paid": 20,
             "service_fee": 5, "items": []},
            {"id": "cancelled", "supplier_id": "supplier", "retailer_id": "store", "status": "Cancelled",
             "created_at": "2026-01-03T00:00:00+00:00", "total": 100, "service_fee": 5, "items": []},
        ])
        await database.invoices.insert_many([
            {"id": "paid", "supplier_id": "supplier", "status": "paid", "amount": 3},
            {"id": "unpaid", "supplier_id": "supplier", "status": "pending", "amount": 7},
        ])

    asyncio.run(seed())
    client = TestClient(server.app)
    client.headers["Authorization"] = f"Bearer {server.create_token('admin')}"
    return client


@pytest.mark.parametrize("uid,partner", [("supplier", "Store"), ("store", "Supplier")])
def test_overview_uses_business_records_and_filters_orders(api, uid, partner):
    response = api.get(f"/api/admin/users/{uid}/overview", params={"start_date": "2026-01-02", "end_date": "2026-01-02"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["summary"]["order_count"] == 1
    assert data["summary"]["sales"] == 100
    assert data["summary"]["outstanding_order_balance_all_time"] == 80
    assert data["connections"][0]["partner_name"] == partner
    assert data["connections"][0]["credit_terms"]["credit_limit"] == 50
    if uid == "supplier":
        assert data["billing"]["rate"] == 5
        assert data["billing"]["paid"] == 3
        assert data["billing"]["unpaid_invoices"] == 7
        assert data["billing"]["unbilled_delivered"] == 5
        assert data["product_count"] == 1


def test_overview_requires_admin(api):
    api.headers["Authorization"] = f"Bearer {server.create_token('store')}"
    assert api.get("/api/admin/users/supplier/overview").status_code == 403


def test_overview_reports_remaining_overdue_debt(api):
    asyncio.run(server.db.invoices.update_one(
        {"id": "unpaid"},
        {"$set": {"paid_amount": 2, "due_date": "2020-01-01T00:00:00+00:00"}},
    ))
    response = api.get("/api/admin/users/supplier/overview")
    assert response.status_code == 200
    billing = response.json()["billing"]
    assert billing["unpaid_invoices"] == 5
    assert billing["overdue_invoices"] == [{
        "id": "unpaid", "invoice_no": None, "due_date": "2020-01-01T00:00:00+00:00", "balance": 5,
    }]


def test_admin_responses_mask_nested_bank_account_ibans(api):
    asyncio.run(server.db.users.update_one({"id": "supplier"}, {"$set": {
        "iban": "GE29NB0000000101904917",
        "bank_accounts": [{"iban": "GE29NB0000000101904917", "bank_name": "Example"}],
    }}))
    for path in ("/api/admin/users", "/api/admin/users/supplier", "/api/admin/users/supplier/overview"):
        response = api.get(path)
        assert response.status_code == 200
        assert "GE29NB0000000101904917" not in response.text


def test_admin_profiles_redact_sensitive_fields_in_related_records(api):
    async def seed():
        await server.db.orders.update_one({"id": "order"}, {"$set": {
            "items": [{"iban": "GE29NB0000000101904917", "access_token": "private-token"}],
        }})
        await server.db.products.update_one({"id": "product"}, {"$set": {
            "metadata": {"iban": "GE29NB0000000101904917", "secret": "private-secret"},
        }})
        await server.db.admin_audit_logs.insert_one({
            "target_user_id": "supplier", "details": {"iban": "GE29NB0000000101904917"},
        })

    asyncio.run(seed())
    for path in ("/api/admin/audit-logs", "/api/admin/distributors/supplier", "/api/admin/users/supplier",
                 "/api/admin/users/supplier/overview"):
        response = api.get(path)
        assert response.status_code == 200
        assert "GE29NB0000000101904917" not in response.text
        assert "private-token" not in response.text
        assert "private-secret" not in response.text


def test_external_orders_appear_in_history_but_not_platform_sales(api):
    asyncio.run(server.db.orders.insert_one({
        "id": "external", "supplier_id": "supplier", "retailer_id": "store", "status": "Delivered",
        "external_order": True, "created_at": "2026-01-04T00:00:00+00:00", "total": 500, "items": [],
    }))
    data = api.get("/api/admin/users/store/overview", params={"page_size": 1}).json()
    assert data["summary"]["order_count"] == 3
    assert data["summary"]["sales"] == 100
    assert data["orders"][0]["id"] == "external"
    assert api.get("/api/admin/users/store/overview", params={"page": 2, "page_size": 1}).json()["orders"][0]["id"] == "cancelled"


def test_dashboard_uses_recorded_sales_and_invoice_balances(api):
    response = api.get("/api/admin/dashboard-summary", params={
        "start_date": "2026-01-02", "end_date": "2026-01-02",
    })
    assert response.status_code == 200, response.text
    data = response.json()
    assert (data["active_suppliers"], data["active_stores"]) == (1, 1)
    assert data["total_orders"] == 1
    assert data["sales"] == 100
    assert data["delivered_commission"] == 5
    assert data["paid_commission_all_time"] == 3
    assert data["unpaid_invoices_all_time"] == 7
    assert data["unbilled_delivered_all_time"] == 5
