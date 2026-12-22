import asyncio
import os
import uuid

import httpx
import pytest

import server
from conftest import validate_temporary_database


pytestmark = pytest.mark.skipif(
    os.environ.get("INVENTORY_REAL_MONGO_TESTS") != "1",
    reason="Requires an isolated MongoDB replica set.",
)


def test_concurrent_orders_acceptance_and_rejection(monkeypatch):
    async def run():
        name = f"inventory_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "inventory_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
        monkeypatch.setattr(server, "schedule_whatsapp_alert", lambda *_args: None)
        store = {
            "id": "store", "role": "retailer", "business_name": "Store", "status": "active",
            "address": "Test street", "lat": 41.7, "lng": 44.8,
        }
        other_store = {**store, "id": "other-store", "business_name": "Other Store"}
        supplier = {"id": "supplier", "role": "supplier", "business_name": "Supplier", "status": "active"}
        try:
            await database.users.insert_many([store, other_store, supplier])
            await database.settings.insert_one({"id": "platform", "fee_type": "percent", "fee_value": 3})
            await database.products.insert_one({
                "id": "product", "supplier_id": "supplier", "name": "Product",
                "price_per_unit": 10, "stock": 20, "moq": 1,
            })
            await database.store_distributor_connections.insert_many([
                {"store_id": sid, "distributor_id": "supplier", "status": "APPROVED"}
                for sid in ("store", "other-store")
            ])
            headers = {"Authorization": f"Bearer {server.create_token('store', store)}"}
            other_headers = {"Authorization": f"Bearer {server.create_token('other-store', other_store)}"}
            supplier_headers = {"Authorization": f"Bearer {server.create_token('supplier', supplier)}"}
            body = {"items": [{"product_id": "product", "supplier_id": "supplier", "name": "Product",
                               "quantity": 20, "unit_price": 10}],
                    "delivery_address": "Test street", "payment_method": "cash"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://test",
            ) as http:
                responses = await asyncio.gather(*[
                    http.post("/api/orders", json=body, headers=store_headers)
                    for store_headers in (headers, other_headers)
                ])
                assert sorted(response.status_code for response in responses) == [200, 409]
                order_id = next(response.json()["orders"][0]["id"] for response in responses
                                if response.status_code == 200)
                stock = await database.products.find_one({"id": "product"})
                assert stock["stock"] == 20 and stock["reserved_stock"] == 20
                assert await server.available_product_stock("supplier", "product", None, 20) == 0
                accept, reject = await asyncio.gather(
                    http.put(f"/api/orders/{order_id}/status", json={"status": "Processing"}, headers=supplier_headers),
                    http.put(f"/api/orders/{order_id}/status", json={"status": "REJECTED"}, headers=supplier_headers),
                )
                assert sorted([accept.status_code, reject.status_code]) == [200, 409]
                stock = await database.products.find_one({"id": "product"})
                order = await database.orders.find_one({"id": order_id})
                assert stock["reserved_stock"] == 0
                assert stock["stock"] == (0 if order["status"] == "Processing" else 20)
                if order["status"] == "Cancelled":
                    assert await server.available_product_stock("supplier", "product", None, 20) == 20
                    await http.put(f"/api/orders/{order_id}/status", json={"status": "REJECTED"},
                                   headers=supplier_headers)
                    assert (await database.products.find_one({"id": "product"}))["stock"] == 20
                    retry = await http.post("/api/orders", json=body, headers=other_headers)
                    assert retry.status_code == 200, retry.text
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())


@pytest.mark.parametrize(("status", "physical"), [("Processing", 0), ("Cancelled", 20)])
def test_reservation_is_finalized_once(monkeypatch, status, physical):
    async def run():
        name = f"inventory_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "inventory_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
        order = {
            "id": "order", "order_no": "ORDER", "supplier_id": "supplier", "retailer_id": "store",
            "status": "Pending", "inventory_state": "reserved",
            "items": [{"product_id": "product", "quantity": 20}],
        }
        try:
            await database.users.insert_one({"id": "supplier", "role": "supplier", "status": "active"})
            await database.products.insert_one({"id": "product", "supplier_id": "supplier", "stock": 20})
            lines = [{"supplier_id": "supplier", "product_id": "product", "warehouse_id": None, "quantity": 20}]
            await server._insert_orders_with_suspension_guard([order], stock_lines=lines)
            stock = await database.products.find_one({"id": "product"})
            assert stock["stock"] == 20 and stock["reserved_stock"] == 20
            assert await server.apply_order_status(order, status)
            assert not await server.apply_order_status(order, status)
            stock = await database.products.find_one({"id": "product"})
            assert stock["stock"] == physical and stock["reserved_stock"] == 0
            assert await database.inventory_movements.count_documents({"type": "sale"}) == (1 if physical == 0 else 0)
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())


def test_warehouse_availability_and_inventory_edits_respect_reservations(monkeypatch):
    async def run():
        name = f"inventory_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "inventory_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        try:
            await database.users.insert_one({"id": "supplier", "role": "supplier", "status": "active"})
            await database.products.insert_one({"id": "product", "supplier_id": "supplier", "stock": 20})
            await database.supplier_warehouses.insert_one({
                "id": "warehouse", "supplier_id": "supplier", "city": "Tbilisi",
                "active": True, "is_default": True,
            })
            await database.warehouse_inventory.insert_one({
                "supplier_id": "supplier", "product_id": "product", "warehouse_id": "warehouse", "stock": 20,
            })
            order = {"id": "order", "supplier_id": "supplier"}
            lines = [{"supplier_id": "supplier", "product_id": "product", "warehouse_id": "warehouse", "quantity": 12}]
            await server._insert_orders_with_suspension_guard([order], stock_lines=lines)
            product = {"id": "product", "supplier_id": "supplier", "stock": 20}
            store_view = await server._apply_regional_product_stock([dict(product)], warehouse_id="warehouse")
            supplier_view = await server._apply_regional_product_stock(
                [dict(product)], warehouse_id="warehouse", available_stock=False,
            )
            assert store_view[0]["stock"] == 8
            assert supplier_view[0]["stock"] == 20
            assert supplier_view[0]["reserved_stock"] == 12
            with pytest.raises(server.HTTPException) as error:
                await server.set_physical_stock("supplier", "product", "warehouse", 11)
            assert error.value.status_code == 409
            assert (await database.warehouse_inventory.find_one({"product_id": "product"}))["stock"] == 20
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())


def test_partial_and_full_returns_are_confirmed_once(monkeypatch):
    async def run():
        name = f"inventory_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "inventory_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
        store = {"id": "store", "role": "retailer", "business_name": "Store", "status": "active"}
        supplier = {"id": "supplier", "role": "supplier", "business_name": "Supplier", "status": "active"}
        try:
            await database.users.insert_many([store, supplier])
            await database.products.insert_one({"id": "product", "supplier_id": "supplier", "stock": 0})
            await database.store_inventory.insert_one({
                "retailer_id": "store", "branch_id": None, "product_id": "product", "on_hand": 1,
            })
            await database.orders.insert_one({
                "id": "order", "order_no": "ORDER", "supplier_id": "supplier", "retailer_id": "store",
                "status": "Delivered", "total": 50, "service_fee": 2.5,
                "items": [{"product_id": "product", "quantity": 5, "unit_price": 10}],
            })
            headers = {"Authorization": f"Bearer {server.create_token('store', store)}"}
            supplier_headers = {"Authorization": f"Bearer {server.create_token('supplier', supplier)}"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://test",
            ) as http:
                for quantity, expected in ((2, 2), (3, 5)):
                    created = await http.post("/api/returns", headers=headers, json={
                        "order_id": "order", "product_id": "product", "quantity": quantity,
                        "reason": "damaged", "comment": "Damaged",
                    })
                    assert created.status_code == 201, created.text
                    assert (await database.products.find_one({"id": "product"}))["stock"] == expected - quantity
                    url = f"/api/supplier/returns/{created.json()['id']}/decision"
                    if quantity == 2:
                        failed = await http.patch(url, headers=supplier_headers, json={"decision": "APPROVED"})
                        assert failed.status_code == 409, failed.text
                        assert (await database.products.find_one({"id": "product"}))["stock"] == 0
                        await database.store_inventory.update_one(
                            {"retailer_id": "store", "product_id": "product"}, {"$set": {"on_hand": 5}},
                        )
                    approved = await http.patch(url, headers=supplier_headers, json={"decision": "APPROVED"})
                    assert approved.status_code == 200, approved.text
                    assert (await database.products.find_one({"id": "product"}))["stock"] == expected
                    duplicate = await http.patch(url, headers=supplier_headers, json={"decision": "APPROVED"})
                    assert duplicate.status_code == 409
                    assert (await database.products.find_one({"id": "product"}))["stock"] == expected
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())
