import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server


@pytest.fixture
def database(monkeypatch):
    database = AsyncMongoMockClient()["distributor_suspension_test"]
    monkeypatch.setattr(server, "db", database)
    monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
    return database


def test_automatic_suspension_requires_all_overdue_invoices_paid(database):
    async def run():
        await database.users.insert_one({"id": "supplier", "role": "supplier", "status": "active"})
        due = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        await database.invoices.insert_many([
            {"id": "one", "invoice_no": "ONE", "supplier_id": "supplier", "amount": 20,
             "status": "pending", "due_date": due},
            {"id": "two", "invoice_no": "TWO", "supplier_id": "supplier", "amount": 30,
             "status": "pending", "due_date": due, "paid_amount": 10},
        ])
        assert await server.recompute_freeze("supplier")
        user = await database.users.find_one({"id": "supplier"})
        assert user["status"] == "suspended"
        assert user["suspension_source"] == "automatic"
        assert user["account_status_history"][-1]["source"] == "automatic"
        first = await database.invoices.find_one({"id": "one"})
        await server.settle_invoice_payment(first, 20, "payment-1")
        user = await database.users.find_one({"id": "supplier"})
        assert user["status"] == "suspended"
        second = await database.invoices.find_one({"id": "two"})
        with pytest.raises(server.HTTPException) as error:
            await server.settle_invoice_payment(second, 20, "partial-payment")
        assert error.value.status_code == 409
        assert (await database.users.find_one({"id": "supplier"}))["status"] == "suspended"
        await server.settle_invoice_payment(second, 30, "payment-2")
        user = await database.users.find_one({"id": "supplier"})
        assert user["status"] == "active"
        assert user["billing_frozen"] is False
        assert [event["status"] for event in user["account_status_history"]] == ["suspended", "active"]

    asyncio.run(run())


def test_payment_does_not_override_manual_suspension(database):
    async def run():
        await database.users.insert_one({
            "id": "supplier", "role": "supplier", "status": "suspended",
            "active": False, "suspension_source": "manual",
        })
        await database.invoices.insert_one({
            "id": "one", "invoice_no": "ONE", "supplier_id": "supplier", "amount": 20,
            "status": "pending", "due_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        })
        await server.settle_invoice_payment(await database.invoices.find_one({"id": "one"}), 20, "payment-1")
        user = await database.users.find_one({"id": "supplier"})
        assert user["status"] == "suspended"
        assert user["suspension_source"] == "manual"
        assert user["billing_frozen"] is True

    asyncio.run(run())


def test_not_yet_overdue_invoice_does_not_suspend(database):
    async def run():
        await database.users.insert_one({"id": "supplier", "role": "supplier", "status": "active"})
        await database.invoices.insert_one({
            "id": "one", "supplier_id": "supplier", "amount": 20, "status": "pending",
            "due_date": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        })
        assert not await server.recompute_freeze("supplier")
        assert (await database.users.find_one({"id": "supplier"}))["status"] == "active"

    asyncio.run(run())


def test_scheduled_check_retries_failed_suspension_notification(database, monkeypatch):
    async def run():
        await database.users.insert_one({"id": "supplier", "role": "supplier", "status": "active"})
        await database.invoices.insert_one({
            "id": "one", "invoice_no": "ONE", "supplier_id": "supplier", "amount": 20,
            "status": "pending", "due_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        })
        calls = []

        async def send(*args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) == 1:
                raise server.HTTPException(503, "notification unavailable")

        monkeypatch.setattr(server, "notify", send)
        await server.check_distributor_suspensions()
        assert (await database.users.find_one({"id": "supplier"}))["status"] == "suspended"
        await server.check_distributor_suspensions()
        assert len(calls) == 2
        assert calls[0][1]["notification_id"] == calls[1][1]["notification_id"]
        assert "ONE" in calls[1][0][1]
        assert "20.00" in calls[1][0][1]

    asyncio.run(run())


def test_suspended_distributor_staff_cannot_accept_orders(database, monkeypatch):
    async def seed():
        await database.users.insert_one({
            "id": "supplier", "role": "supplier", "status": "suspended", "active": False,
        })
        await database.orders.insert_one({
            "id": "order", "order_no": "ORD-1", "supplier_id": "supplier",
            "retailer_id": "store", "status": "Pending", "payment_method": "cash",
        })

    asyncio.run(seed())
    actor = {
        "id": "staff", "role": "supplier", "supplier_id": "supplier",
        "supplier_access_role": "branch_manager", "operational_permissions": ["orders"],
    }
    monkeypatch.setattr(server, "supplier_warehouse_id", lambda *_args: asyncio.sleep(0, result=None))
    server.app.dependency_overrides[server.get_current_user] = lambda: actor
    try:
        api = TestClient(server.app)
        assert api.put("/api/orders/order/status", json={"status": "Processing"}).status_code == 403
        assert api.post("/api/supplier/orders/bulk-status", json={
            "order_ids": ["order"], "status": "APPROVED",
        }).status_code == 403
        assert asyncio.run(database.orders.find_one({"id": "order"}))["status"] == "Pending"
    finally:
        server.app.dependency_overrides.pop(server.get_current_user, None)


def test_suspended_distributor_cannot_create_manual_external_order(
    database, monkeypatch, mock_guarded_order_insert,
):
    asyncio.run(database.users.insert_one({
        "id": "supplier", "role": "supplier", "status": "suspended",
    }))
    mock_guarded_order_insert(database)
    asyncio.run(database.products.insert_one({"id": "product", "supplier_id": "supplier"}))
    reserved = [{"supplier_id": "supplier", "product_id": "product", "warehouse_id": None, "quantity": 1}]
    restored = []

    async def restore(lines):
        restored.extend(lines)

    monkeypatch.setattr(server, "deduct_inventory", lambda *_args, **_kwargs: asyncio.sleep(0, result=reserved))
    monkeypatch.setattr(server, "restore_inventory", restore)
    monkeypatch.setattr(server, "supplier_warehouse_id", lambda *_args: asyncio.sleep(0, result=None))
    monkeypatch.setattr(server, "_warehouse_for_supplier_location", lambda *_args: asyncio.sleep(0, result=None))
    server.app.dependency_overrides[server.get_current_user] = lambda: {
        "id": "supplier", "role": "supplier", "supplier_access_role": "global_admin",
    }
    try:
        response = TestClient(server.app).post("/api/external-orders", json={
            "customer_name": "Customer", "delivery_address": "Store address", "lat": 41.7, "lng": 44.8,
            "item_name": "Item", "product_id": "product", "quantity": 1, "unit_price": 10, "external_order": True,
        })
        assert response.status_code == 403
        assert asyncio.run(database.orders.count_documents({})) == 0
        assert restored == reserved
    finally:
        server.app.dependency_overrides.pop(server.get_current_user, None)
