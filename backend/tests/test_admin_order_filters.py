import asyncio

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server


@pytest.fixture
def admin_orders(monkeypatch):
    database = AsyncMongoMockClient()["admin_order_filters"]
    monkeypatch.setattr(server, "db", database)
    server.app.dependency_overrides[server.get_current_user] = lambda: {"id": "admin", "role": "admin"}
    yield TestClient(server.app), database
    server.app.dependency_overrides.pop(server.get_current_user, None)


def insert(database, orders):
    asyncio.run(database.orders.insert_many(orders))


def order(oid, **fields):
    return {
        "id": oid, "order_no": f"ORD-{oid}", "retailer_id": "store-1", "retailer_name": "Corner Shop",
        "supplier_id": "supplier-1", "supplier_name": "Distributor", "status": "Pending",
        "created_at": "2025-01-02T00:00:00+00:00", "total": 100, "amount_paid": 0,
        "items": [], **fields,
    }


def test_search_queries_all_pages_and_related_users(admin_orders):
    client, db = admin_orders
    insert(db, [order(f"{i:04}", created_at=f"2025-01-02T00:{i // 60:02}:{i % 60:02}+00:00")
                for i in range(205)])
    asyncio.run(db.users.insert_one({"id": "store-1", "name": "Nino", "phone": "555123456"}))
    for query in ("ord-0000", "CORNER", "disTrib", "nInO", "123456", "pend"):
        result = client.get("/api/admin/orders", params={"search": query, "limit": 10}).json()
        assert result["total"] == (1 if query == "ord-0000" else 205)
    assert client.get("/api/admin/orders", params={"search": ".*"}).json()["total"] == 0
    result = client.get("/api/admin/orders", params={"search": "corner", "limit": 10, "offset": 200}).json()
    assert result["total"] == 205 and len(result["orders"]) == 5
    assert result["orders"][-1]["id"] == "0000"


def test_combined_filters_dates_and_historical_options(admin_orders):
    client, db = admin_orders
    insert(db, [
        order("old", created_at="2024-12-31T20:00:00+00:00", amount_paid=40, status="Delivered"),
        order("outside", created_at="2024-12-31T19:59:59+00:00", amount_paid=40, status="Delivered"),
        order("other", created_at="2025-01-01T19:59:59+00:00", amount_paid=40,
              status="Delivered", supplier_id="supplier-2", supplier_name="Old Distributor"),
        order("end", created_at="2025-01-01T20:00:00+00:00", amount_paid=40, status="Delivered"),
    ])
    result = client.get("/api/admin/orders", params={
        "date_from": "2025-01-01", "date_to": "2025-01-01", "payment": "partial",
        "status": "Delivered", "supplier_id": "supplier-1", "retailer_id": "store-1",
        "search": "shop",
    })
    assert result.status_code == 200
    assert [row["id"] for row in result.json()["orders"]] == ["old"]
    options = client.get("/api/admin/order-filter-options").json()
    assert {"id": "supplier-2", "name": "Old Distributor"} in options["suppliers"]
    assert {"id": "store-1", "name": "Corner Shop"} in options["retailers"]
    assert client.get("/api/admin/orders", params={"date_from": "2025-01-02", "date_to": "2025-01-01"}).status_code == 422


def test_payment_filter_agrees_with_returned_status_for_legacy_orders(admin_orders):
    client, db = admin_orders
    legacy_paid = order("legacy-paid", paid_at_checkout=True)
    legacy_paid.pop("amount_paid")
    legacy_unpaid = order("legacy-unpaid")
    legacy_unpaid.pop("amount_paid")
    insert(db, [legacy_paid, legacy_unpaid, order("partial", amount_paid=40),
                order("paid", amount_paid=100), order("zero", total=0),
                order("rounded", amount_paid=0.004)])
    for filter_value, expected, ids in (
        ("paid", "PAID", {"legacy-paid", "paid"}),
        ("partial", "PARTIAL", {"partial"}),
        ("unpaid", "UNPAID", {"legacy-unpaid", "zero", "rounded"}),
    ):
        response = client.get("/api/admin/orders", params={"payment": filter_value})
        assert response.status_code == 200, response.text
        rows = response.json()["orders"]
        assert {row["id"] for row in rows} == ids
        assert all(row["paymentStatus"] == expected for row in rows)


def test_admin_endpoints_require_admin(admin_orders):
    client, _db = admin_orders
    server.app.dependency_overrides[server.get_current_user] = lambda: {"id": "store", "role": "retailer"}
    assert client.get("/api/admin/orders").status_code == 403
    assert client.get("/api/admin/order-filter-options").status_code == 403
