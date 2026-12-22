import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server


RETAILER = {"id": "store-1", "role": "retailer", "store_access_role": "global_admin",
           "business_name": "Corner Shop", "city": "თბილისი", "status": "active"}
SUPPLIER = {"id": "distributor-1", "role": "supplier", "business_name": "Distro",
            "status": "active", "identification_number": "123456789"}
ORDER_BODY = {
    "items": [{"product_id": "product-1", "name": "Forged Tea", "supplier_id": "distributor-1",
                "quantity": 5, "unit_price": 0.01}],
    "delivery_address": "Store address", "payment_method": "cash",
}


@pytest.fixture
def order_client(monkeypatch, mock_guarded_order_insert):
    database = AsyncMongoMockClient()["store_order_connections_test"]

    async def seed():
        await database.users.insert_many([dict(RETAILER), dict(SUPPLIER)])
        await database.products.insert_one({
            "id": "product-1", "supplier_id": "distributor-1", "name": "Tea",
            "image": "", "price_per_unit": 12.0, "moq": 1, "stock": 100,
            "tier_pricing": [{"min_qty": 10, "price": 10.0}],
        })
        await database.custom_prices.insert_one({
            "store_id": "store-1", "distributor_id": "distributor-1",
            "product_id": "product-1", "custom_price": 7.5,
        })

    asyncio.run(seed())
    monkeypatch.setattr(server, "db", database)
    mock_guarded_order_insert(database)
    monkeypatch.setattr(server, "get_settings", lambda: asyncio.sleep(0, result={
        "fee_type": "percent", "fee_value": 0, "fee_payer": "supplier",
    }))
    monkeypatch.setattr(server, "resolve_store_branch", lambda *_args: asyncio.sleep(0, result="branch-1"))
    monkeypatch.setattr(server, "_store_city", lambda *_args: asyncio.sleep(0, result=None))
    monkeypatch.setattr(server, "_store_routing_address", lambda *_args: asyncio.sleep(0, result="Store address"))
    monkeypatch.setattr(server, "_store_branch_delivery_location", lambda *_args: asyncio.sleep(
        0, result=("Store address", {"lat": 41.7, "lng": 44.8}, None)))
    monkeypatch.setattr(server, "_warehouse_for_supplier_location", lambda *_args: asyncio.sleep(0, result=None))
    monkeypatch.setattr(server, "deduct_inventory", lambda *_args, **_kwargs: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(server, "log_financial_event", lambda *_args, **_kwargs: asyncio.sleep(0))
    monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
    monkeypatch.setattr(server, "schedule_whatsapp_alert", lambda *_args, **_kwargs: None)
    server.app.dependency_overrides[server.get_current_user] = lambda: RETAILER
    yield TestClient(server.app), database
    server.app.dependency_overrides.pop(server.get_current_user, None)


def test_store_cannot_create_order_before_connection_approval(order_client):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-1", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "PENDING",
    }))

    response = client.post("/api/orders", json=ORDER_BODY)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "CONNECTION_REQUIRED"
    assert asyncio.run(database.orders.count_documents({})) == 0


def test_suspended_distributor_remains_visible_but_cannot_receive_orders(order_client):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-1", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "APPROVED",
    }))
    asyncio.run(database.users.update_one({"id": "distributor-1"}, {"$set": {"status": "suspended"}}))
    connections = client.get("/api/connections/mine")
    assert connections.status_code == 200
    assert connections.json()[0]["distributor"]["status"] == "suspended"
    response = client.post("/api/orders", json=ORDER_BODY)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "DISTRIBUTOR_SUSPENDED"
    assert asyncio.run(database.orders.count_documents({})) == 0


def test_approved_connection_uses_custom_price_not_client_price(order_client):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-1", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "APPROVED", "discount_percent": 0,
    }))

    response = client.post("/api/orders", json=ORDER_BODY)

    assert response.status_code == 200, response.text
    order = response.json()["orders"][0]
    assert order["items"][0]["unit_price"] == 7.5
    assert order["items"][0]["name"] == "Tea"
    assert order["total"] == 37.5
    stored = asyncio.run(database.orders.find_one({"id": order["id"]}))
    assert stored["items"][0]["unit_price"] == 7.5


def test_new_order_snapshots_supplier_commission_rate(order_client):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-rate", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "APPROVED", "discount_percent": 0,
    }))
    asyncio.run(database.users.update_one({"id": "distributor-1"}, {"$set": {"platform_commission_rate": 4}}))
    response = client.post("/api/orders", json=ORDER_BODY)
    assert response.status_code == 200, response.text
    order_id = response.json()["orders"][0]["id"]
    created = asyncio.run(database.orders.find_one({"id": order_id}))
    assert created["fee_value"] == 4
    assert created["fee_source"] == "supplier"
    assert created["service_fee"] == 1.5
    asyncio.run(database.users.update_one({"id": "distributor-1"}, {"$set": {"platform_commission_rate": 9}}))
    assert asyncio.run(database.orders.find_one({"id": order_id}))["fee_value"] == 4


def test_active_store_offer_price_is_charged_and_regular_partner_price_is_listed(order_client):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-offer", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "APPROVED", "discount_percent": 0,
    }))
    expires_at = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    asyncio.run(database.product_offers.insert_one({
        "id": "offer-1", "product_id": "product-1", "distributor_id": "distributor-1",
        "store_id": "store-1", "offer_price": 5.0, "status": "active",
        "created_at": datetime.now(timezone.utc).isoformat(), "expiresAt": expires_at,
    }))

    response = client.post("/api/orders", json=ORDER_BODY)

    assert response.status_code == 200, response.text
    order = response.json()["orders"][0]
    assert order["items"][0]["unit_price"] == 5.0
    assert order["items"][0]["list_price"] == 7.5
    assert order["total"] == 25.0
    stored = asyncio.run(database.orders.find_one({"id": order["id"]}))
    assert stored["items"][0]["unit_price"] == 5.0
    assert stored["items"][0]["list_price"] == 7.5


def test_frozen_approved_connection_cannot_place_order(order_client):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-frozen", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "APPROVED", "order_blocked": True,
        "order_blocked_reason": "Overdue balance", "order_blocked_debt_amount": 25,
    }))

    response = client.post("/api/orders", json=ORDER_BODY)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "DISTRIBUTOR_ORDERS_FROZEN"
    assert response.json()["detail"]["distributors"] == [{
        "id": "distributor-1", "reason": "Overdue balance", "debt_amount": 25,
    }]
    assert asyncio.run(database.orders.count_documents({})) == 0


def test_frozen_connection_marks_partner_pricing_as_not_orderable(order_client):
    _client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-frozen", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "APPROVED", "order_blocked": True, "order_blocked_reason": "Debt",
        "order_blocked_debt_amount": 25,
    }))

    products = asyncio.run(server._apply_partner_pricing([{
        "id": "product-1", "supplier_id": "distributor-1", "name": "Tea", "price_per_unit": 12,
    }], "store-1"))

    assert products[0]["order_blocked"] is True
    assert products[0]["can_order"] is False
    assert products[0]["order_block_reason"] == "Debt"
    assert products[0]["order_blocked_debt_amount"] == 25


def test_frozen_connection_cannot_start_price_negotiation(order_client):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-frozen", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "APPROVED", "order_blocked": True, "order_blocked_reason": "Debt",
    }))

    response = client.post("/api/price-negotiations", json={
        "product_id": "product-1", "quantity": 2, "proposed_price": 5,
    })

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "DISTRIBUTOR_ORDERS_FROZEN"
    assert asyncio.run(database.price_negotiations.count_documents({})) == 0


@pytest.mark.parametrize("gateway", ["tbc", "bog"])
def test_hosted_bank_checkout_requires_approved_connection(order_client, monkeypatch, gateway):
    client, database = order_client
    asyncio.run(database.store_distributor_connections.insert_one({
        "id": "connection-1", "store_id": "store-1", "distributor_id": "distributor-1",
        "status": "PENDING",
    }))
    monkeypatch.setenv("APP_BASE_URL", "https://shop.example")
    monkeypatch.setattr(server, "validate_tbc_configuration", lambda: None)
    monkeypatch.setattr(server, "validate_bog_configuration", lambda: None)

    response = client.post(f"/api/payments/{gateway}/checkout", json=ORDER_BODY)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "CONNECTION_REQUIRED"
    assert asyncio.run(database.orders.count_documents({})) == 0
