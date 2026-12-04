from datetime import datetime, timedelta, timezone

import asyncio
import sys
from pathlib import Path
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server

SUPPLIER = {
    "id": "supplier-1", "role": "supplier", "supplier_access_role": "global_admin",
    "business_name": "North Distribution",
}
RETAILER = {"id": "store-1", "role": "retailer", "business_name": "Corner Shop", "phone": "+995555000001"}


def install(monkeypatch):
    database = AsyncMongoMockClient()["supplier_store_management_test"]
    delivered_at = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()

    async def seed():
        await database.users.insert_many([dict(SUPPLIER), dict(RETAILER)])
        await database.store_distributor_connections.insert_one({
            "id": "connection-1", "store_id": "store-1", "distributor_id": "supplier-1",
            "status": "APPROVED", "discount_percent": 5,
        })
        await database.credit_terms.insert_one({
            "supplier_id": "supplier-1", "retailer_id": "store-1",
            "credit_limit": 500, "payment_due_days": 14,
        })
        await database.orders.insert_many([
            {"id": "delivered-1", "order_no": "ORD-1", "supplier_id": "supplier-1",
             "retailer_id": "store-1", "retailer_name": "Corner Shop", "status": "Delivered",
             "total": 100, "amount_paid": 20, "delivered_at": delivered_at,
             "created_at": delivered_at, "payment_method": "consignment"},
            {"id": "active-1", "order_no": "ORD-2", "supplier_id": "supplier-1",
             "retailer_id": "store-1", "retailer_name": "Corner Shop", "status": "Processing",
             "total": 30, "amount_paid": 0, "created_at": datetime.now(timezone.utc).isoformat()},
        ])

    asyncio.run(seed())
    monkeypatch.setattr(server, "db", database)
    monkeypatch.setattr(server.web_push, "schedule", lambda *_args: None)
    sent_sms = []

    async def sms_result(phone, message):
        sent_sms.append((phone, message))
        return {"status": "failed", "error": "provider_unavailable"}

    monkeypatch.setattr(server.sms_service, "send_sms", sms_result)
    server.app.dependency_overrides[server.get_current_user] = lambda: SUPPLIER
    return TestClient(server.app), database, sent_sms


def teardown_function():
    server.app.dependency_overrides.pop(server.get_current_user, None)


def test_sms_adapter_reports_missing_configuration_without_sending(monkeypatch):
    for name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER"):
        monkeypatch.delenv(name, raising=False)

    result = asyncio.run(server.sms_service.send_sms("+995555000001", "Status update"))

    assert result == {"status": "not_configured"}


def test_store_management_returns_existing_stats_debt_and_is_supplier_scoped(monkeypatch):
    client, _database, _sent_sms = install(monkeypatch)
    try:
        response = client.get("/api/supplier/stores/store-1/management")
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["statistics"]["order_count"] == 2
        assert data["statistics"]["active_order_count"] == 1
        assert data["statistics"]["delivered_order_count"] == 1
        assert data["statistics"]["turnover"] == 130
        assert data["credit"]["outstanding_balance"] == 80
        assert data["credit"]["overdue_balance"] == 80
        assert data["connection"]["discount_percent"] == 5

        server.app.dependency_overrides[server.get_current_user] = lambda: {
            **SUPPLIER, "id": "supplier-2",
        }
        assert client.get("/api/supplier/stores/store-1/management").status_code == 404
    finally:
        teardown_function()


def test_store_management_handles_empty_history_and_zero_debt(monkeypatch):
    client, database, _sent_sms = install(monkeypatch)
    asyncio.run(database.orders.delete_many({}))
    try:
        response = client.get("/api/supplier/stores/store-1/management")
        assert response.status_code == 200
        data = response.json()
        assert data["statistics"]["order_count"] == 0
        assert data["statistics"]["turnover"] == 0
        assert data["statistics"]["first_order_at"] is None
        assert data["statistics"]["last_order_at"] is None
        assert data["credit"]["outstanding_balance"] == 0
        assert data["credit"]["overdue_balance"] == 0
    finally:
        teardown_function()


def test_partner_list_exposes_live_order_debt_and_individual_pricing(monkeypatch):
    client, database, _sent_sms = install(monkeypatch)
    try:
        response = client.get("/api/connections/partners", params={"status": "APPROVED"})
        assert response.status_code == 200, response.text
        store = response.json()[0]
        assert store["order_count"] == 2
        assert store["outstanding_balance"] == 80
        assert store["has_individual_prices"] is True

        asyncio.run(database.orders.update_one(
            {"id": "delivered-1"}, {"$set": {"amount_paid": 100}},
        ))
        paid = client.get("/api/connections/partners", params={"status": "APPROVED"}).json()[0]
        assert paid["outstanding_balance"] == 0

        asyncio.run(database.store_distributor_connections.update_one(
            {"id": "connection-1"}, {"$set": {"discount_percent": 0}},
        ))
        standard = client.get("/api/connections/partners", params={"status": "APPROVED"}).json()[0]
        assert standard["has_individual_prices"] is False

        asyncio.run(database.custom_prices.insert_one({
            "id": "custom-price-1", "distributor_id": "supplier-1",
            "store_id": "store-1", "product_id": "product-1", "custom_price": 7.5,
        }))
        individual = client.get("/api/connections/partners", params={"status": "APPROVED"}).json()[0]
        assert individual["has_individual_prices"] is True
    finally:
        teardown_function()


def test_freeze_requires_reason_and_blocks_orders_even_when_sms_fails(monkeypatch):
    client, database, sent_sms = install(monkeypatch)
    body = {"reason_code": "overdue", "reason": "ვადაგადაცილებული დავალიანება"}
    try:
        invalid = client.post("/api/supplier/stores/store-1/freeze", json={"reason_code": "other", "reason": " "})
        assert invalid.status_code == 422

        frozen = client.post("/api/supplier/stores/store-1/freeze", json=body)
        assert frozen.status_code == 200, frozen.text
        assert frozen.json()["sms"]["status"] == "failed"
        assert sent_sms and sent_sms[0][0] == RETAILER["phone"]
        saved = asyncio.run(database.store_distributor_connections.find_one({"id": "connection-1"}))
        assert saved["status"] == "APPROVED"
        assert saved["order_blocked"] is True
        assert saved["order_blocked_reason"] == body["reason"]
        assert saved["order_blocked_debt_amount"] == 80
        assert client.post(f"/api/supplier/stores/store-1/freeze", json=body).status_code == 409

        server.app.dependency_overrides[server.get_current_user] = lambda: RETAILER
        checkout = client.post("/api/orders", json={
            "items": [{"product_id": "product-1", "name": "Tea", "supplier_id": "supplier-1",
                       "quantity": 1, "unit_price": 1}],
            "delivery_address": "Store address", "payment_method": "cash",
        })
        assert checkout.status_code == 403
        assert checkout.json()["detail"]["code"] == "DISTRIBUTOR_ORDERS_FROZEN"

        server.app.dependency_overrides[server.get_current_user] = lambda: SUPPLIER
        assert client.post("/api/supplier/stores/store-1/activate").status_code == 409
    finally:
        teardown_function()


def test_activation_after_overdue_balance_is_settled(monkeypatch):
    client, database, sent_sms = install(monkeypatch)
    try:
        assert client.post("/api/supplier/stores/store-1/freeze", json={
            "reason_code": "debt", "reason": "გადასახდელი დავალიანება",
        }).status_code == 200
        asyncio.run(database.orders.update_one({"id": "delivered-1"}, {"$set": {"amount_paid": 100}}))

        response = client.post("/api/supplier/stores/store-1/activate")
        assert response.status_code == 200, response.text
        assert response.json()["order_blocked"] is False
        assert response.json()["sms"]["status"] == "failed"
        connection = asyncio.run(database.store_distributor_connections.find_one({"id": "connection-1"}))
        assert connection["order_blocked"] is False
        assert connection["last_order_block_reason"] == "გადასახდელი დავალიანება"
        assert [event["action"] for event in connection["order_block_history"]] == ["frozen", "activated"]
        assert client.post("/api/supplier/stores/store-1/activate").status_code == 409
        assert len(sent_sms) == 2
    finally:
        teardown_function()


def test_unexpected_sms_adapter_exception_does_not_undo_freeze(monkeypatch):
    client, database, _sent_sms = install(monkeypatch)

    async def broken_sms(_phone, _message):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(server.sms_service, "send_sms", broken_sms)
    try:
        response = client.post("/api/supplier/stores/store-1/freeze", json={
            "reason_code": "other", "reason": "Operational review",
        })

        assert response.status_code == 200, response.text
        assert response.json()["sms"]["status"] == "failed"
        connection = asyncio.run(database.store_distributor_connections.find_one({"id": "connection-1"}))
        assert connection["order_blocked"] is True
        assert connection["last_status_sms_status"] == "failed"
    finally:
        teardown_function()