import asyncio
from datetime import datetime

import pytest
import httpx
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server

RETAILER = {"id": "store-1", "role": "retailer", "store_access_role": "global_admin",
            "business_name": "Corner Shop", "city": "თბილისი", "status": "active"}


def supplier(sid, iban):
    return {"id": sid, "role": "supplier", "business_name": sid.upper(), "status": "active",
            "iban": iban, "bank_name": "Bank " + sid}


BODY = {
    "items": [
        {"product_id": "chips", "name": "x", "supplier_id": "d1", "quantity": 2, "unit_price": 0.01},
        {"product_id": "juice", "name": "x", "supplier_id": "d2", "quantity": 3, "unit_price": 0.01},
    ],
    "delivery_address": "Store address", "payment_method": "cash",
}


@pytest.fixture
def split_client(monkeypatch, mock_guarded_order_insert):
    database = AsyncMongoMockClient()["split_checkout_test"]

    async def seed():
        await database.users.insert_many([RETAILER, supplier("d1", "GE00AA0000000000000001"), supplier("d2", "GE00BB0000000000000002")])
        await database.products.insert_many([
            {"id": "chips", "supplier_id": "d1", "name": "Chips", "price_per_unit": 10.0, "moq": 1, "stock": 50, "tier_pricing": []},
            {"id": "juice", "supplier_id": "d2", "name": "Juice", "price_per_unit": 4.0, "moq": 1, "stock": 50, "tier_pricing": []},
        ])
        await database.store_distributor_connections.insert_many([
            {"store_id": "store-1", "distributor_id": d, "status": "APPROVED", "discount_percent": 0} for d in ("d1", "d2")
        ])

    asyncio.run(seed())
    state = {"deducted": [], "restored": [], "fail_second_order": False}

    async def deduct(lines, **_kwargs):
        state["deducted"].extend(lines)
        return list(lines)

    async def restore(lines):
        state["restored"].extend(lines)

    monkeypatch.setattr(server, "db", database)
    mock_guarded_order_insert(database)
    monkeypatch.setattr(server, "get_settings", lambda: asyncio.sleep(0, result={"fee_type": "percent", "fee_value": 3, "fee_payer": "supplier"}))
    monkeypatch.setattr(server, "resolve_store_branch", lambda *_a: asyncio.sleep(0, result="branch-1"))
    monkeypatch.setattr(server, "_store_branch_delivery_location", lambda *_a: asyncio.sleep(0, result=("Store address", {"lat": 1, "lng": 1}, None)))
    monkeypatch.setattr(server, "_store_routing_address", lambda *_a: asyncio.sleep(0, result="Store address"))
    monkeypatch.setattr(server, "_warehouse_for_supplier_location", lambda *_a: asyncio.sleep(0, result=None))
    monkeypatch.setattr(server, "deduct_inventory", deduct)
    monkeypatch.setattr(server, "restore_inventory", restore)
    monkeypatch.setattr(server, "log_financial_event", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr(server, "notify", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr(server, "schedule_whatsapp_alert", lambda *_a, **_k: None)
    server.app.dependency_overrides[server.get_current_user] = lambda: RETAILER
    yield TestClient(server.app), database, state
    server.app.dependency_overrides.pop(server.get_current_user, None)


def test_checkout_records_full_order_amount_without_commission_payout(split_client):
    client, database, _state = split_client
    response = client.post("/api/orders", json=BODY)
    assert response.status_code == 200, response.text
    data = response.json()
    orders = {o["supplier_id"]: o for o in data["orders"]}
    assert set(orders) == {"d1", "d2"}
    assert orders["d1"]["total"] == 20.0 and orders["d2"]["total"] == 12.0
    assert all(i["supplier_id"] == s for s, o in orders.items() for i in o["items"])
    assert data["paid"] is False
    assert data["charged"] == 0

    assert asyncio.run(database.payouts.count_documents({})) == 0
    stored = asyncio.run(database.orders.find({}).to_list(10))
    assert {o["checkout_id"] for o in stored} == {data["checkout_id"]}
    assert all(o["amount_paid"] == 0 for o in stored)
    assert all(o.get("paid_at_checkout") is not True for o in stored)
    assert all(o.get("commission_settled") is not True for o in stored)
    assert sum(o["service_fee"] for o in stored) == pytest.approx(0.96)
    assert all("service_fee" not in o for o in data["orders"])


def test_consignment_requires_stable_idempotency_key():
    with pytest.raises(server.HTTPException) as error:
        server._consignment_request_key(None, "store-1", "actor-1", None)
    assert error.value.status_code == 400


@pytest.mark.parametrize("price,expected", [("199.99", 409), ("200.00", 200), ("250.00", 200)])
def test_minimum_order_uses_server_price_and_is_per_distributor(split_client, price, expected):
    client, database, _state = split_client
    asyncio.run(database.users.update_one({"id": "d1"}, {"$set": {
        "minimum_order_enabled": True, "minimum_order_amount": "200.00",
    }}))
    asyncio.run(database.products.update_one({"id": "chips"}, {"$set": {"price_per_unit": float(price)}}))
    payload = {**BODY, "items": [{**BODY["items"][0], "quantity": 1}, BODY["items"][1]]}
    response = client.post("/api/orders", json=payload)
    assert response.status_code == expected, response.text
    if expected == 409:
        detail = response.json()["detail"]
        assert detail["code"] == "MINIMUM_ORDER_NOT_MET"
        assert detail["distributor_id"] == "d1"
        assert detail["missing"] == 0.01
        assert asyncio.run(database.orders.count_documents({})) == 0
    else:
        assert len(response.json()["orders"]) == 2


def test_minimum_order_disabled_or_unspecified_does_not_restrict_orders(split_client):
    client, database, _state = split_client
    asyncio.run(database.users.update_one({"id": "d1"}, {"$set": {
        "minimum_order_enabled": False, "minimum_order_amount": "200.00",
    }}))
    asyncio.run(database.users.update_one({"id": "d2"}, {"$set": {
        "minimum_order_enabled": True, "minimum_order_amount": None,
    }}))
    response = client.post("/api/orders", json=BODY)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("minimum,expected", [("90.00", 200), ("90.01", 409)])
def test_minimum_order_uses_discounted_partner_price(split_client, minimum, expected):
    client, database, _state = split_client
    asyncio.run(database.users.update_one({"id": "d1"}, {"$set": {
        "minimum_order_enabled": True, "minimum_order_amount": minimum,
    }}))
    asyncio.run(database.products.update_one({"id": "chips"}, {"$set": {"price_per_unit": 100}}))
    asyncio.run(database.store_distributor_connections.update_one(
        {"store_id": "store-1", "distributor_id": "d1"}, {"$set": {"discount_percent": 10}},
    ))
    payload = {**BODY, "items": [{**BODY["items"][0], "quantity": 1}]}
    response = client.post("/api/orders", json=payload)
    assert response.status_code == expected, response.text
    if expected == 200:
        assert response.json()["orders"][0]["total"] == 90
    else:
        assert response.json()["detail"]["missing"] == 0.01
        assert asyncio.run(database.orders.count_documents({})) == 0


def test_minimum_order_settings_authorization_validation_and_history(split_client):
    client, database, _state = split_client
    response = client.put("/api/supplier/minimum-order", json={"enabled": True, "amount": "200.00"})
    assert response.status_code == 403
    server.app.dependency_overrides[server.get_current_user] = lambda: {
        **supplier("d1", ""), "supplier_access_role": "branch_manager", "supplier_id": "d1",
    }
    response = client.put("/api/supplier/minimum-order", json={"enabled": True, "amount": "200.00"})
    assert response.status_code == 403
    server.app.dependency_overrides[server.get_current_user] = lambda: supplier("d1", "")
    response = client.put("/api/supplier/minimum-order", json={"enabled": True, "amount": "200.001"})
    assert response.status_code == 422
    response = client.put("/api/supplier/minimum-order", json={"enabled": True, "amount": "200.00"})
    assert response.status_code == 200, response.text
    assert response.json() == {"enabled": True, "amount": "200.00"}
    saved = asyncio.run(database.users.find_one({"id": "d1"}))
    assert saved["minimum_order_history"][0]["after"] == response.json()
    assert "minimum_order_amount" not in asyncio.run(database.users.find_one({"id": "d2"}))
    assert client.get("/api/supplier/minimum-order").json() == response.json()


@pytest.mark.parametrize("gateway", ["tbc", "bog"])
def test_bank_checkout_checks_minimum_before_starting_payment(split_client, monkeypatch, gateway):
    client, database, _state = split_client
    asyncio.run(database.users.update_one({"id": "d1"}, {"$set": {
        "minimum_order_enabled": True, "minimum_order_amount": "20.01",
    }}))
    monkeypatch.setenv("APP_BASE_URL", "https://distro.example")
    monkeypatch.setattr(server, "gateway_credentials", lambda *_args: {})
    monkeypatch.setattr(server, "validate_tbc_configuration", lambda: None)
    monkeypatch.setattr(server, "validate_bog_configuration", lambda: None)
    response = client.post(f"/api/payments/{gateway}/checkout", json={**BODY, "payment_method": gateway})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "MINIMUM_ORDER_NOT_MET"
    assert asyncio.run(database.orders.count_documents({})) == 0


def test_bank_checkout_reserves_order_before_suspension(split_client, monkeypatch):
    client, database, _state = split_client
    monkeypatch.setenv("APP_BASE_URL", "https://example.test")
    monkeypatch.setattr(server, "gateway_credentials", lambda *_args: {})
    monkeypatch.setattr(server, "validate_tbc_configuration", lambda: None)

    async def create_payment(*_args):
        assert await database.orders.count_documents({"supplier_id": "d1"}) == 1
        assert await database.checkout_reconciliations.count_documents({
            "status": "awaiting_bank_confirmation",
        }) == 1
        await database.users.update_one({"id": "d1"}, {"$set": {"status": "suspended"}})
        return "provider-id", {
            "status": "Created", "links": [{"rel": "approval_url", "uri": "https://example.test/checkout"}],
        }

    monkeypatch.setattr(server, "create_tbc_payment", create_payment)
    response = client.post("/api/payments/tbc/checkout", json={**BODY, "payment_method": "tbc"})
    assert response.status_code == 200
    assert asyncio.run(database.orders.count_documents({"supplier_id": "d1"})) == 1
    assert asyncio.run(database.bank_payments.count_documents({})) == 1
    assert asyncio.run(database.checkout_reconciliations.count_documents({"status": "bank_checkout_created"})) == 1


def test_bank_checkout_timeout_preserves_one_reconcilable_order_per_supplier(split_client, monkeypatch):
    client, database, state = split_client
    monkeypatch.setenv("APP_BASE_URL", "https://example.test")
    monkeypatch.setattr(server, "gateway_credentials", lambda *_args: {})
    monkeypatch.setattr(server, "validate_tbc_configuration", lambda: None)

    async def timeout(*_args):
        raise httpx.TimeoutException("provider timeout")

    monkeypatch.setattr(server, "create_tbc_payment", timeout)
    response = client.post("/api/payments/tbc/checkout", json={**BODY, "payment_method": "tbc"})
    assert response.status_code == 503
    orders = asyncio.run(database.orders.find({}).to_list(None))
    assert len(orders) == 2
    assert all(order["checkout_verification_required"] is True for order in orders)
    reconciliation = asyncio.run(database.checkout_reconciliations.find_one({}))
    assert reconciliation["status"] == "awaiting_bank_confirmation"
    assert set(reconciliation["order_ids"]) == {order["id"] for order in orders}
    assert not state["restored"]


@pytest.mark.parametrize("method", ["cash", "bank_transfer", "consignment", "tbc", "bog"])
@pytest.mark.parametrize("price,expected", [(19.99, 409), (20.00, 200), (20.01, 200)])
def test_minimum_order_applies_before_each_checkout_path(split_client, monkeypatch, method, price, expected):
    client, database, state = split_client
    asyncio.run(database.users.update_one({"id": "d1"}, {"$set": {
        "minimum_order_enabled": True, "minimum_order_amount": "20.00",
    }}))
    asyncio.run(database.products.update_one({"id": "chips"}, {"$set": {"price_per_unit": price}}))
    provider_calls = []
    consignment_calls = []

    async def tbc_payment(*args):
        provider_calls.append(args)
        return "provider-id", {"status": "Created", "links": [{"rel": "approval_url", "uri": "https://example.test/checkout"}]}

    async def bog_payment(*args):
        provider_calls.append(args)
        return "provider-id", {"_links": {"redirect": {"href": "https://example.test/checkout"}}}

    async def consignment_commit(_body, _user, _owner, orders, stock_lines, _key):
        consignment_calls.append((orders, stock_lines))
        return {"checkout_id": orders[0]["checkout_id"], "orders": orders, "paid": False, "charged": 0}, []

    monkeypatch.setenv("APP_BASE_URL", "https://example.test")
    monkeypatch.setattr(server, "gateway_credentials", lambda *_args: {})
    monkeypatch.setattr(server, "validate_tbc_configuration", lambda: None)
    monkeypatch.setattr(server, "validate_bog_configuration", lambda: None)
    monkeypatch.setattr(server, "create_tbc_payment", tbc_payment)
    monkeypatch.setattr(server, "create_bog_order", bog_payment)
    monkeypatch.setattr(server, "bog_callback_url", lambda: "https://example.test/callback")
    monkeypatch.setattr(server, "_next_payment_reference", lambda: asyncio.sleep(0, result="REF-INV-1234"))
    monkeypatch.setattr(server, "_commit_consignment_checkout", consignment_commit)

    payload = {**BODY, "items": [{**BODY["items"][0], "quantity": 1, "unit_price": 999}],
               "payment_method": method}
    route = f"/api/payments/{method}/checkout" if method in {"tbc", "bog"} else "/api/orders"
    response = client.post(route, json=payload, headers={"Idempotency-Key": "minimum-boundary-test"})
    assert response.status_code == expected, response.text
    if expected == 409:
        assert response.json()["detail"]["code"] == "MINIMUM_ORDER_NOT_MET"
        assert not state["deducted"] and not provider_calls and not consignment_calls
        assert asyncio.run(database.orders.count_documents({})) == 0
        assert asyncio.run(database.bank_payments.count_documents({})) == 0
    elif method in {"tbc", "bog"}:
        assert len(provider_calls) == 1
        assert asyncio.run(database.orders.count_documents({})) == 1
        assert asyncio.run(database.bank_payments.count_documents({})) == 1
    elif method == "consignment":
        assert len(consignment_calls) == 1
        assert consignment_calls[0][0][0]["total"] == price
    else:
        assert response.json()["orders"][0]["total"] == price
        assert asyncio.run(database.orders.count_documents({})) == 1


def test_delivered_orders_share_invoice_with_creation_time_rate_snapshots(split_client, monkeypatch):
    from contextlib import asynccontextmanager
    client, database, _state = split_client
    active_rate = {"value": 3.0}

    async def get_active_settings():
        return {"fee_type": "percent", "fee_value": active_rate["value"], "fee_payer": "supplier",
                "issuer_confirmed": True, "issuer_name": "Test issuer",
                "issuer_tax_id": "test-tax-id", "issuer_iban": "GE01ZZ0000000000000000"}

    @asynccontextmanager
    async def mock_billing_transaction():
        yield None

    monkeypatch.setattr(server, "get_settings", get_active_settings)
    monkeypatch.setattr(server, "_billing_transaction", mock_billing_transaction)
    stored_orders = []
    for payment_method in ("cash", "cash"):
        response = client.post("/api/orders", json={**BODY, "payment_method": payment_method})
        assert response.status_code == 200, response.text
        stored_orders.extend(response.json()["orders"])
        active_rate["value"] = 7.5

    delivered_at = datetime.now(server.moneylib.PLATFORM_TZ).isoformat()
    ids = [order["id"] for order in stored_orders]
    expected_rates = {}
    for order in stored_orders:
        persisted = asyncio.run(database.orders.find_one({"id": order["id"]}))
        expected_rates[persisted["order_no"]] = (persisted["payment_method"], persisted["fee_value"])
        asyncio.run(database.orders.update_one({"id": order["id"]}, {"$set": {
            "status": "Delivered", "delivered_at": delivered_at,
            "commission_amount": persisted["service_fee"],
        }}))

    for payment_method in ("bank_transfer", "consignment", "tbc", "bog"):
        order_id = f"order-{payment_method}"
        invoice_order = {
            "id": order_id, "order_no": order_id.upper(), "supplier_id": "d1", "supplier_name": "D1",
            "retailer_id": "store-1", "retailer_name": "Corner Shop", "status": "Delivered",
            "external_order": False, "total": 10.0, "service_fee": 0.75,
            "commission_amount": 0.75, "commission_rate": 7.5, "commission_gross_amount": 0.75,
            "fee_value": 7.5, "fee_type": "percent", "fee_payer": "supplier",
            "payment_method": payment_method, "delivered_at": delivered_at, "items": [],
        }
        asyncio.run(database.orders.insert_one(invoice_order))
        expected_rates[invoice_order["order_no"]] = (payment_method, 7.5)

    period = delivered_at[:7]
    generated = asyncio.run(server.do_generate_invoices(period))
    invoices = asyncio.run(database.invoices.find({"period": period}).to_list(10))

    assert len(generated) == len(invoices) == 2
    invoiced_orders = asyncio.run(database.invoice_line_items.find({
        "invoice_id": {"$in": [invoice["id"] for invoice in invoices]},
    }).to_list(None))
    assert len(invoiced_orders) == len(ids) + 4
    actual_snapshots = {
        line["order_no"]: (line["payment_method"], line["commission_rate"])
        for line in invoiced_orders
    }
    assert actual_snapshots == expected_rates
    assert {line["payment_method"] for line in invoiced_orders} == {
        "cash", "bank_transfer", "consignment", "tbc", "bog",
    }
    assert asyncio.run(server.do_generate_invoices(period)) == []
    assert asyncio.run(database.invoices.count_documents({"period": period})) == 2


def test_failed_order_creation_does_not_create_orders_or_deduct_stock(split_client, monkeypatch):
    client, database, state = split_client
    calls = {"n": 0}
    original = server.notify

    async def failing_notify(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return await original(*args, **kwargs)

    monkeypatch.setattr(server, "notify", failing_notify)
    with pytest.raises(RuntimeError):
        client.post("/api/orders", json=BODY)
    assert asyncio.run(database.orders.count_documents({})) == 0
    assert asyncio.run(database.payouts.count_documents({})) == 0
    assert not state["deducted"] and not state["restored"]


@pytest.mark.parametrize("payment_method", ["online", "card"])
def test_simulator_only_card_methods_are_rejected(split_client, payment_method):
    client, database, _state = split_client

    response = client.post("/api/orders", json={**BODY, "payment_method": payment_method})

    assert response.status_code == 400
    assert "hosted TBC or BOG" in response.json()["detail"]
    assert asyncio.run(database.orders.count_documents({})) == 0


def test_tbc_hosted_checkout_records_full_amount_only_after_provider_confirmation(split_client, monkeypatch):
    client, database, _state = split_client
    provider_session = {}
    async def get_settings():
        return {"fee_type": "percent", "fee_value": 3, "fee_payer": "supplier", "payment_provider": "tbc"}

    async def create_payment(payment_id, _amount, _return_url, _user_ip):
        provider_session["id"] = payment_id
        return "provider-pay-id", {
            "status": "Created",
            "links": [{"rel": "approval_url", "uri": "https://bank.example/checkout"}],
        }

    async def get_payment(_pay_id):
        return {
            "payId": "provider-pay-id", "merchantPaymentId": provider_session["id"],
            "amount": {"total": 32, "currency": "GEL"}, "status": "Succeeded",
        }

    monkeypatch.setenv("APP_BASE_URL", "https://distro.example")
    monkeypatch.setattr(server, "get_settings", get_settings)
    monkeypatch.setattr(server, "gateway_credentials", lambda *_args: {})
    monkeypatch.setattr(server, "validate_tbc_configuration", lambda: None)
    monkeypatch.setattr(server, "create_tbc_payment", create_payment)
    monkeypatch.setattr(server, "get_tbc_payment", get_payment)

    started = client.post("/api/payments/tbc/checkout", json={**BODY, "payment_method": "tbc"})

    assert started.status_code == 200, started.text
    assert started.json()["redirect_url"] == "https://bank.example/checkout"
    orders = asyncio.run(database.orders.find({}).to_list(10))
    assert len(orders) == 2
    assert all(order["amount_paid"] == 0 for order in orders)
    assert all(order.get("commission_settled") is not True for order in orders)

    payment_id = started.json()["payment_id"]
    status = client.get(f"/api/payments/tbc/{payment_id}")

    assert status.status_code == 200, status.text
    assert status.json()["status"] == "Succeeded"
    updated = asyncio.run(database.orders.find({}).to_list(10))
    assert sum(order["amount_paid"] for order in updated) == 32
    assert all(order.get("supplier_payout") is None for order in updated)
    assert all(order.get("commission_settled") is not True for order in updated)
    assert asyncio.run(database.payouts.count_documents({})) == 0
