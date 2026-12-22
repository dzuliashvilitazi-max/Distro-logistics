import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import server
from conftest import validate_temporary_database


pytestmark = pytest.mark.skipif(
    os.environ.get("SUSPENSION_REAL_MONGO_TESTS") != "1",
    reason="Requires an explicitly isolated MongoDB replica set.",
)


def test_suspension_serializes_with_order_creation_and_payment(monkeypatch):
    async def run():
        name = f"suspension_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "suspension_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
        try:
            await database.users.insert_one({
                "id": "supplier", "role": "supplier", "status": "active", "active": True,
            })
            due = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            await database.invoices.insert_many([
                {"id": f"inv-{number}", "invoice_no": f"INV-{number}", "supplier_id": "supplier",
                 "status": "pending", "amount": 10, "due_date": due}
                for number in range(2)
            ])
            await asyncio.gather(*(server.recompute_freeze("supplier") for _ in range(8)))
            user = await database.users.find_one({"id": "supplier"})
            assert user["status"] == "suspended"
            assert len(user["account_status_history"]) == 1
            with pytest.raises(server.HTTPException) as error:
                await server._insert_orders_with_suspension_guard([{"id": "blocked", "supplier_id": "supplier"}])
            assert error.value.status_code == 403
            assert await database.orders.count_documents({}) == 0
            invoices = await database.invoices.find({}).to_list(None)
            await asyncio.gather(*(server.settle_invoice_payment(invoice, 10, invoice["id"]) for invoice in invoices))
            user = await database.users.find_one({"id": "supplier"})
            assert user["status"] == "active"
            assert [event["status"] for event in user["account_status_history"]] == ["suspended", "active"]
            await server._insert_orders_with_suspension_guard([{"id": "allowed", "supplier_id": "supplier"}])
            assert await database.orders.count_documents({}) == 1
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())


def test_admin_suspension_wins_over_concurrent_payment_and_can_be_restored(monkeypatch):
    async def run():
        name = f"suspension_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "suspension_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        monkeypatch.setattr(server, "notify", lambda *_args, **_kwargs: asyncio.sleep(0))
        try:
            await database.users.insert_one({
                "id": "supplier", "role": "supplier", "status": "active", "active": True,
            })
            await database.orders.insert_one({"id": "existing", "supplier_id": "supplier", "status": "Delivered"})
            invoice = {
                "id": "invoice", "invoice_no": "INV-1", "supplier_id": "supplier",
                "status": "pending", "amount": 10,
                "due_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
            }
            await database.invoices.insert_one(invoice)
            await server.recompute_freeze("supplier")
            original_recompute = server.recompute_freeze
            payment_waiting = asyncio.Event()
            resume_payment = asyncio.Event()

            async def delay_payment(supplier_id):
                payment_waiting.set()
                await resume_payment.wait()
                return await original_recompute(supplier_id)

            monkeypatch.setattr(server, "recompute_freeze", delay_payment)
            payment = asyncio.create_task(server.settle_invoice_payment(invoice, 10, "payment"))
            await asyncio.wait_for(payment_waiting.wait(), timeout=5)
            admin = {"id": "admin", "name": "Admin", "role": "admin"}
            await server.set_user_status(
                "supplier", server.StatusUpdate(status="suspended", reason="Manual review"), admin,
            )
            resume_payment.set()
            await payment
            user = await database.users.find_one({"id": "supplier"})
            assert user["status"] == "suspended" and user["suspension_source"] == "manual"
            monkeypatch.setattr(server, "recompute_freeze", original_recompute)
            await server.set_user_status("supplier", server.StatusUpdate(status="active"), admin)
            user = await database.users.find_one({"id": "supplier"})
            assert user["status"] == "active" and user["billing_frozen"] is False
            assert [event["status"] for event in user["account_status_history"]] == [
                "suspended", "suspended", "active",
            ]
            assert (await database.orders.find_one({"id": "existing"}))["status"] == "Delivered"
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())


def test_order_write_waits_for_concurrent_suspension_transaction(monkeypatch):
    async def run():
        name = f"suspension_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "suspension_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        try:
            await database.users.insert_one({
                "id": "supplier", "role": "supplier", "status": "active", "active": True,
            })
            async with await mongo.start_session() as session:
                session.start_transaction()
                await database.users.update_one(
                    {"id": "supplier"},
                    {"$set": {"status": "suspended", "suspension_source": "manual"},
                     "$inc": {"suspension_revision": 1}},
                    session=session,
                )
                checkout = asyncio.create_task(server._insert_orders_with_suspension_guard([
                    {"id": "racing-order", "supplier_id": "supplier"},
                ]))
                await asyncio.sleep(0.1)
                await session.commit_transaction()
                with pytest.raises(server.HTTPException) as error:
                    await asyncio.wait_for(checkout, timeout=10)
                assert error.value.status_code == 403
            assert await database.orders.count_documents({}) == 0
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())


def test_order_acceptance_waits_for_concurrent_suspension(monkeypatch):
    async def run():
        name = f"suspension_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "suspension_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        try:
            await database.users.insert_one({
                "id": "supplier", "role": "supplier", "status": "active", "active": True,
            })
            order = {"id": "order", "supplier_id": "supplier", "status": "Pending"}
            await database.orders.insert_one(dict(order))
            async with await mongo.start_session() as session:
                session.start_transaction()
                await database.users.update_one(
                    {"id": "supplier"},
                    {"$set": {"status": "suspended", "suspension_source": "manual"},
                     "$inc": {"suspension_revision": 1}},
                    session=session,
                )
                acceptance = asyncio.create_task(server.apply_order_status(
                    order, "Processing", enforce_supplier_access=True,
                ))
                await asyncio.sleep(0.1)
                await session.commit_transaction()
                with pytest.raises(server.HTTPException) as error:
                    await asyncio.wait_for(acceptance, timeout=10)
                assert error.value.status_code == 403
            assert (await database.orders.find_one({"id": "order"}))["status"] == "Pending"
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())


def test_bank_timeout_reconciliation_does_not_duplicate_reserved_orders(monkeypatch):
    async def run():
        name = f"suspension_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "suspension_test_")
        mongo = server.AsyncIOMotorClient(os.environ["MONGO_URL"])
        database = mongo[name]
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "client", mongo)
        try:
            await database.users.insert_one({
                "id": "supplier", "role": "supplier", "status": "active",
            })
            orders = [{"_id": "checkout:order", "id": "order", "supplier_id": "supplier"}]
            identity = server._checkout_reconciliation_identity("tbc", "store", 10, orders, [])
            await server._insert_orders_with_suspension_guard(orders, {
                "_id": "payment", **identity, "status": "awaiting_bank_confirmation",
                "orders_state": "stored",
            })
            assert (await database.checkout_reconciliations.find_one({"_id": "payment"}))["order_ids"] == ["order"]
            for _ in range(2):
                await server._record_checkout_timeout("payment", "tbc", "store", 10, orders, [])
            assert await database.orders.count_documents({}) == 1
            assert (await database.orders.find_one({"id": "order"}))["checkout_verification_required"] is True
            assert (await database.checkout_reconciliations.find_one({"_id": "payment"}))["orders_state"] == "stored"
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())
