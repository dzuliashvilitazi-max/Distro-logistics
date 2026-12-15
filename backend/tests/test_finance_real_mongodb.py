import asyncio
import os
import uuid
from datetime import datetime, timezone

import pytest
import httpx
from pymongo.errors import OperationFailure

import server
from conftest import validate_temporary_database


@pytest.mark.skipif(
    os.environ.get("FINANCE_REAL_MONGO_TESTS") != "1",
    reason="Requires explicit opt-in to a real MongoDB replica set.",
)
def test_manual_invoice_summary_and_concurrent_generation():
    async def run():
        previous_db, previous_client = server.db, server.client
        test_client = server.AsyncIOMotorClient(
            server.mongo_url, **server.safeguards.mongo_client_options(server.mongo_url, os.environ),
        )
        database = test_client[f"fi_{uuid.uuid4().hex}"]
        validate_temporary_database(database.name, "fi_")
        collections = (
            "users", "settings", "orders", "invoices", "commission_ledger",
            "notifications", "invoice_email_attempts", "products", "inventory_movements",
            "checkout_reconciliations", "invoice_line_items",
        )
        try:
            for name in collections:
                await database.create_collection(name)
            await database.invoices.create_index("invoice_no", unique=True, sparse=True)
            await database.invoice_line_items.create_index([("invoice_id", 1), ("position", 1)], unique=True)
            await database.commission_ledger.create_index("id", unique=True)
            await database.notifications.create_index("id", unique=True)
            server.db, server.client = database, test_client
            await database.settings.insert_one({
                "id": "platform", "fee_type": "percent", "fee_value": 3,
                "fee_payer": "supplier", "issuer_confirmed": True,
                "issuer_name": "Integration test issuer", "issuer_tax_id": "integration-test",
                "issuer_iban": "GE01ZZ0000000000000000",
            })
            supplier_id = uuid.uuid4().hex
            supplier = {"id": supplier_id, "role": "supplier", "business_name": "Integration test supplier"}
            await database.users.insert_one(supplier)
            await database.orders.insert_many([
                {"id": uuid.uuid4().hex, "order_no": "ORD-CURRENT", "supplier_id": supplier_id,
                 "status": "Delivered", "total": 100, "service_fee": 3, "items": [],
                 "delivered_at": datetime.now(timezone.utc).isoformat()},
                {"id": uuid.uuid4().hex, "order_no": "ORD-HISTORICAL", "supplier_id": supplier_id,
                 "status": "Delivered", "total": 200, "service_fee": 6, "items": [],
                 "delivered_at": "2020-01-01T00:00:00+00:00"},
                {"id": uuid.uuid4().hex, "order_no": "ORD-RETURN", "supplier_id": supplier_id,
                 "status": "Delivered", "total": 50, "commission_rate": 4,
                 "items": [{"unit_price": 10, "returned_quantity": 1}],
                 "delivered_at": datetime.now(timezone.utc).isoformat()},
            ])

            before = await server.supplier_billing_summary(supplier)
            assert before["accrued_commission"] == 4.6
            assert before["payable_total"] == 4.6
            dashboard = await server.admin_financials({"id": "integration-admin", "role": "admin"})
            assert dashboard["suppliers"][0]["accrued_commission"] == 4.6

            results = await asyncio.gather(
                server.do_generate_invoices(supplier_id=supplier_id),
                server.do_generate_invoices(supplier_id=supplier_id),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    assert (isinstance(result, OperationFailure) and (
                        result.code in (112, 251, 11000) or result.has_error_label("TransientTransactionError")
                    )) or (
                        isinstance(result, server.HTTPException) and result.status_code == 409
                    ), result
            assert await database.invoices.count_documents({"supplier_id": supplier_id}) == 1
            assert await database.commission_ledger.count_documents({"supplier_id": supplier_id}) == 3
            invoice = await database.invoices.find_one({"supplier_id": supplier_id})
            assert invoice["amount"] == 10.6
            assert "line_items" not in invoice
            assert invoice["line_storage"] == "separate"
            assert invoice["line_item_count"] == 3
            first_page = await server.invoice_lines(invoice["id"], limit=2, skip=0, user=supplier)
            second_page = await server.invoice_lines(invoice["id"], limit=2, skip=2, user=supplier)
            assert first_page["total"] == second_page["total"] == 3
            assert len(first_page["items"]) == 2 and len(second_page["items"]) == 1
            assert {line["order_no"] for line in first_page["items"] + second_page["items"]} == {
                "ORD-CURRENT", "ORD-HISTORICAL", "ORD-RETURN",
            }
            assert (await server.invoice_lines(invoice["id"], limit=2, skip=3, user=supplier))["items"] == []
            with pytest.raises(server.HTTPException) as error:
                await server.invoice_lines(invoice["id"], limit=2, skip=0,
                                           user={"id": uuid.uuid4().hex, "role": "supplier"})
            assert error.value.status_code == 404
            rendered = await server.invoice_pdf(invoice["id"], user=supplier)
            pdf_data = b"".join([chunk async for chunk in rendered.body_iterator])
            assert pdf_data.startswith(b"%PDF")
            legacy_lines_id = uuid.uuid4().hex
            await database.invoices.insert_one({
                "id": legacy_lines_id, "supplier_id": supplier_id,
                "line_items": [{"order_no": "legacy-a"}, {"order_no": "legacy-b"}],
            })
            legacy_page = await server.invoice_lines(legacy_lines_id, limit=1, skip=1, user=supplier)
            assert legacy_page["items"] == [{"order_no": "legacy-b"}] and legacy_page["total"] == 2
            response = server.Response()
            invoice_list = await server.list_invoices(response=response, user=supplier)
            assert all("line_items" not in item for item in invoice_list)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://test",
            ) as http:
                token = server.create_token(supplier_id, supplier)
                headers = {"Authorization": f"Bearer {token}"}
                page = await http.get(f"/api/invoices/{legacy_lines_id}/lines?limit=1&skip=1", headers=headers)
                assert page.status_code == 200 and page.json()["items"] == [{"order_no": "legacy-b"}]
                assert (await http.get(f"/api/invoices/{legacy_lines_id}/lines?limit=201",
                                       headers=headers)).status_code == 422
                assert (await http.get(f"/api/invoices/{legacy_lines_id}/lines")).status_code == 401
            await database.invoices.delete_one({"id": legacy_lines_id})
            email_claims = await asyncio.gather(
                server._claim_invoice_email(invoice["id"], "invoice"),
                server._claim_invoice_email(invoice["id"], "invoice"),
                return_exceptions=True,
            )
            assert sum(isinstance(result, str) for result in email_claims) == 1
            assert sum(
                isinstance(result, server.HTTPException) and result.status_code == 409
                for result in email_claims
            ) == 1
            with pytest.raises(server.HTTPException) as error:
                await server._claim_invoice_email(invoice["id"], "invoice")
            assert error.value.status_code == 409
            assert await database.invoice_email_attempts.count_documents({"invoice_id": invoice["id"]}) == 1
            await database.invoices.update_one(
                {"id": invoice["id"]}, {"$set": {"due_soon_reminder_email_status": "failed"}},
            )
            with pytest.raises(server.HTTPException) as error:
                await server._claim_invoice_email(invoice["id"], "due_soon_reminder")
            assert error.value.status_code == 409
            legacy_id = uuid.uuid4().hex
            await database.invoices.insert_one({
                "id": legacy_id, "supplier_id": uuid.uuid4().hex, "invoice_email_status": "pending",
            })
            with pytest.raises(server.HTTPException) as error:
                await server._claim_invoice_email(legacy_id, "invoice")
            assert error.value.status_code == 409
            assert await database.invoice_email_attempts.count_documents({"invoice_id": legacy_id}) == 0
            await server.notify(
                supplier_id, "Integration test", "billing", invoice_id=invoice["id"],
                notification_id=f"invoice-issued-{invoice['id']}",
            )
            assert await database.notifications.count_documents({"id": f"invoice-issued-{invoice['id']}"}) == 1

            invoiced = await server.supplier_billing_summary(supplier)
            assert invoiced["accrued_commission"] == 0
            assert invoiced["unpaid_invoice_total"] == 10.6
            assert invoiced["payable_total"] == 10.6

            transaction_id = f"integration-{uuid.uuid4().hex}"
            await server.settle_invoice_payment(
                invoice, amount=10.6, reference=invoice["payment_reference"], transaction_id=transaction_id,
            )
            settled = await database.invoices.find_one({"id": invoice["id"]})
            await server.settle_invoice_payment(
                settled, amount=10.6, reference=invoice["payment_reference"], transaction_id=transaction_id,
            )
            paid = await server.supplier_billing_summary(supplier)
            assert paid["unpaid_invoice_total"] == 0
            assert paid["payable_total"] == 0
            assert paid["paid_commission_total"] == 10.6
            assert await database.notifications.count_documents({"id": f"invoice-bank-{transaction_id}"}) == 1

            other_supplier = uuid.uuid4().hex
            order_id = uuid.uuid4().hex
            await database.users.insert_one({"id": other_supplier, "role": "supplier"})
            await database.orders.insert_one({
                "id": order_id, "order_no": "ORD-ROLLBACK", "supplier_id": other_supplier,
                "status": "Delivered", "total": 100, "service_fee": 3, "items": [],
                "delivered_at": datetime.now(timezone.utc).isoformat(),
            })
            await database.commission_ledger.insert_one({"id": f"accrual:{order_id}"})
            with pytest.raises(server.HTTPException) as error:
                await server.do_generate_invoices(supplier_id=other_supplier)
            assert error.value.status_code == 409
            assert not (await database.orders.find_one({"id": order_id})).get("invoice_id")
            assert await database.invoices.count_documents({"supplier_id": other_supplier}) == 0

            line_failure_supplier = uuid.uuid4().hex
            line_failure_order = uuid.uuid4().hex
            await database.users.insert_one({"id": line_failure_supplier, "role": "supplier"})
            await database.orders.insert_one({
                "id": line_failure_order, "order_no": "ORD-LINE-ROLLBACK",
                "supplier_id": line_failure_supplier, "status": "Delivered", "total": 100,
                "service_fee": 3, "items": [], "delivered_at": datetime.now(timezone.utc).isoformat(),
            })
            validator = {"$jsonSchema": {"bsonType": "object", "required": ["integration_required"]}}
            await database.command({"collMod": "invoice_line_items", "validator": validator})
            try:
                with pytest.raises(OperationFailure):
                    await server.do_generate_invoices(supplier_id=line_failure_supplier)
                assert not (await database.orders.find_one({"id": line_failure_order})).get("invoice_id")
                assert await database.invoices.count_documents({"supplier_id": line_failure_supplier}) == 0
                assert await database.commission_ledger.count_documents({"order_id": line_failure_order}) == 0
            finally:
                await database.command({"collMod": "invoice_line_items", "validator": {}})

            payment_id, product_id, checkout_order_id = (uuid.uuid4().hex for _ in range(3))
            await database.products.insert_one({
                "id": product_id, "supplier_id": supplier_id, "stock": 5,
            })
            reserved = await server.deduct_inventory([{
                "supplier_id": supplier_id, "product_id": product_id, "warehouse_id": None, "quantity": 2,
            }], reference=payment_id)
            checkout_orders = [{
                "id": checkout_order_id, "supplier_id": supplier_id, "retailer_id": "integration-retailer",
                "status": "Pending", "payment_status": "Pending", "payment_method": "bog",
                "items": [{"product_id": product_id, "quantity": 2}], "checkout_id": payment_id,
            }]
            await server._record_checkout_timeout(
                payment_id, "bog", "integration-retailer", 10.0, checkout_orders, reserved,
            )
            await server._record_checkout_timeout(
                payment_id, "bog", "integration-retailer", 10.0, checkout_orders, reserved,
            )
            assert (await database.products.find_one({"id": product_id}))["stock"] == 3
            assert await database.orders.count_documents({"id": checkout_order_id}) == 1
            pending = await database.checkout_reconciliations.find_one({"_id": payment_id})
            assert pending["status"] == "awaiting_bank_confirmation"
            assert pending["orders_state"] == "stored"
            assert pending["reserved_items"] == reserved
            with pytest.raises(server.HTTPException) as error:
                await server._record_checkout_timeout(
                    payment_id, "bog", "integration-retailer", 11.0, checkout_orders, reserved,
                )
            assert error.value.status_code == 409
            assert await database.orders.count_documents({"id": checkout_order_id}) == 1

            failure_payment_id, failure_order_id = uuid.uuid4().hex, uuid.uuid4().hex
            failure_reserved = await server.deduct_inventory([{
                "supplier_id": supplier_id, "product_id": product_id, "warehouse_id": None, "quantity": 1,
            }], reference=failure_payment_id)
            failure_orders = [{
                "id": failure_order_id, "supplier_id": supplier_id, "retailer_id": "integration-retailer",
                "status": "Pending", "payment_status": "Pending", "payment_method": "bog",
                "items": [{"product_id": product_id, "quantity": 1}], "checkout_id": failure_payment_id,
            }]
            validator = {"$jsonSchema": {"bsonType": "object", "required": ["integration_required"]}}
            await database.command({"collMod": "checkout_reconciliations", "validator": validator})
            try:
                with pytest.raises(server.HTTPException) as error:
                    await server._record_checkout_timeout(
                        failure_payment_id, "bog", "integration-retailer", 10.0, failure_orders, failure_reserved,
                    )
                assert error.value.status_code == 503
                assert failure_payment_id in error.value.detail
                assert await database.checkout_reconciliations.find_one({"_id": failure_payment_id}) is None
                assert await database.orders.find_one({"id": failure_order_id}) is None
                assert (await database.products.find_one({"id": product_id}))["stock"] == 2
            finally:
                await database.command({"collMod": "checkout_reconciliations", "validator": {}})

            await database.command({"collMod": "orders", "validator": validator})
            try:
                with pytest.raises(server.HTTPException) as error:
                    await server._record_checkout_timeout(
                        failure_payment_id, "bog", "integration-retailer", 10.0, failure_orders, failure_reserved,
                    )
                assert error.value.status_code == 503
                pending = await database.checkout_reconciliations.find_one({"_id": failure_payment_id})
                assert pending["orders_state"] == "pending"
                assert await database.orders.find_one({"id": failure_order_id}) is None
                assert (await database.products.find_one({"id": product_id}))["stock"] == 2
            finally:
                await database.command({"collMod": "orders", "validator": {}})
            await server._record_checkout_timeout(
                failure_payment_id, "bog", "integration-retailer", 10.0, failure_orders, failure_reserved,
            )
            pending = await database.checkout_reconciliations.find_one({"_id": failure_payment_id})
            assert pending["orders_state"] == "stored"
            assert await database.orders.count_documents({"id": failure_order_id}) == 1
        finally:
            pending_push = tuple(server.web_push._tasks)
            if pending_push:
                await asyncio.gather(*pending_push, return_exceptions=True)
            for name in collections:
                await database.drop_collection(name)
            assert not await database.list_collection_names()
            server.db, server.client = previous_db, previous_client
            test_client.close()

    asyncio.run(run())


@pytest.mark.skipif(
    os.environ.get("FINANCE_REAL_MONGO_TESTS") != "1",
    reason="Requires explicit opt-in to a real MongoDB replica set.",
)
def test_commission_audit_transaction_and_failed_audit_rollback():
    async def run():
        previous_db, previous_client, previous_audit_db = server.db, server.client, server.audit_db
        test_client = server.AsyncIOMotorClient(
            server.mongo_url, **server.safeguards.mongo_client_options(server.mongo_url, os.environ),
        )
        test_audit_client = server.AsyncIOMotorClient(
            server.mongo_url, **server.safeguards.mongo_client_options(server.mongo_url, os.environ),
        )
        database = test_client[f"fi_{uuid.uuid4().hex}"]
        audit_database = test_audit_client[f"fa_{uuid.uuid4().hex}"]
        validate_temporary_database(database.name, "fi_")
        validate_temporary_database(audit_database.name, "fa_")
        collections = ("users", "orders", "financial_audit_logs", "account_activity")
        try:
            for name in collections:
                await database.create_collection(name)
            await audit_database.create_collection("financial_audit_logs")
            server.db, server.client, server.audit_db = database, test_client, None
            admin = {"id": uuid.uuid4().hex, "name": "Integration admin", "role": "admin"}
            supplier_id = uuid.uuid4().hex
            await database.users.insert_many([admin, {
                "id": supplier_id, "role": "supplier", "platform_commission_rate": 2.5,
            }])
            await database.orders.insert_one({"id": "old", "supplier_id": supplier_id, "fee_value": 3.0})
            headers = {"Authorization": f"Bearer {server.create_token(admin['id'], admin)}"}
            body = {"enabled": True, "customCommissionType": "percent",
                    "customCommissionValue": 5, "commissionPayer": "supplier"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://test",
            ) as http:
                path = f"/api/admin/users/{supplier_id}/commission"
                assert (await http.put(path, headers=headers, json=body)).status_code == 200
                supplier = await database.users.find_one({"id": supplier_id})
                assert supplier["platform_commission_rate"] == 5
                assert len(supplier["platform_commission_history"]) == 1
                assert (await database.orders.find_one({"id": "old"}))["fee_value"] == 3.0
                event = await database.financial_audit_logs.find_one({"entity_id": supplier_id})
                assert event["before"]["rate"] == 2.5 and event["after"]["rate"] == 5
                validator = {"$jsonSchema": {"bsonType": "object", "required": ["integration_required"]}}
                await database.command({"collMod": "financial_audit_logs", "validator": validator})
                try:
                    failed = await http.put(path, headers=headers, json={**body, "customCommissionValue": 6})
                    assert failed.status_code == 503
                    supplier = await database.users.find_one({"id": supplier_id})
                    assert supplier["platform_commission_rate"] == 5
                    assert len(supplier["platform_commission_history"]) == 1
                    assert await database.financial_audit_logs.count_documents({"entity_id": supplier_id}) == 1
                finally:
                    await database.command({"collMod": "financial_audit_logs", "validator": {}})
                assert (await http.put(path, headers=headers, json={"enabled": False})).status_code == 200
                supplier = await database.users.find_one({"id": supplier_id})
                assert supplier["platform_commission_rate"] is None
                assert len(supplier["platform_commission_history"]) == 2
                assert await database.financial_audit_logs.count_documents({"entity_id": supplier_id}) == 2
                concurrent = await asyncio.gather(*(
                    http.put(path, headers=headers, json={**body, "customCommissionValue": rate})
                    for rate in (6, 7)
                ))
                assert all(result.status_code in (200, 503) for result in concurrent)
                successful = sum(result.status_code == 200 for result in concurrent)
                assert successful >= 1
                supplier = await database.users.find_one({"id": supplier_id})
                assert len(supplier["platform_commission_history"]) == 2 + successful
                assert await database.financial_audit_logs.count_documents({"entity_id": supplier_id}) == 2 + successful
                assert supplier["platform_commission_rate"] == supplier["platform_commission_history"][-1]["rate"]
                await audit_database.command({
                    "collMod": "financial_audit_logs",
                    "validator": {"$jsonSchema": {"bsonType": "object", "required": ["integration_required"]}},
                })
                with pytest.raises(OperationFailure):
                    await audit_database.financial_audit_logs.insert_one({"action": "integration-test"})
                server.audit_db = audit_database
                blocked = await http.put(path, headers=headers, json=body)
                assert blocked.status_code == 503
                unchanged = await database.users.find_one({"id": supplier_id})
                assert unchanged["platform_commission_rate"] == supplier["platform_commission_rate"]
                assert unchanged["platform_commission_history"] == supplier["platform_commission_history"]
                assert await database.financial_audit_logs.count_documents({"entity_id": supplier_id}) == 2 + successful
                assert await audit_database.financial_audit_logs.count_documents({}) == 0
                await audit_database.command({"collMod": "financial_audit_logs", "validator": {}})
                applied = await http.put(path, headers=headers, json=body)
                assert applied.status_code == 200
                changed = await database.users.find_one({"id": supplier_id})
                assert changed["platform_commission_rate"] == 5
                assert len(changed["platform_commission_history"]) == len(supplier["platform_commission_history"]) + 1
                audit = await audit_database.financial_audit_logs.find_one({"entity_id": supplier_id})
                assert audit["before"]["rate"] == supplier["platform_commission_rate"]
                assert audit["after"]["rate"] == 5
                assert await database.financial_audit_logs.count_documents({"entity_id": supplier_id}) == 2 + successful
        finally:
            try:
                for name in collections:
                    await database.drop_collection(name)
                await audit_database.drop_collection("financial_audit_logs")
                assert not await database.list_collection_names()
                assert not await audit_database.list_collection_names()
            finally:
                server.db, server.client, server.audit_db = previous_db, previous_client, previous_audit_db
                test_client.close()
                test_audit_client.close()

    asyncio.run(run())


@pytest.mark.skipif(
    os.environ.get("FINANCE_REAL_MONGO_TESTS") != "1",
    reason="Requires explicit opt-in to a real MongoDB replica set.",
)
def test_invoice_size_guards_leave_database_unchanged():
    async def run():
        previous_db, previous_client = server.db, server.client
        options = server.safeguards.mongo_client_options(server.mongo_url, os.environ)
        options["socketTimeoutMS"] = 180000
        options["compressors"] = "zlib"
        test_client = server.AsyncIOMotorClient(server.mongo_url, **options)
        database = test_client[f"fg_{uuid.uuid4().hex}"]
        validate_temporary_database(database.name, "fg_")
        collections = ("users", "settings", "orders", "invoices", "commission_ledger", "invoice_line_items")
        try:
            for name in collections:
                await database.create_collection(name)
            server.db, server.client = database, test_client
            supplier_id = uuid.uuid4().hex
            supplier = {"id": supplier_id, "role": "supplier", "business_name": "Integration supplier"}
            await database.users.insert_one(supplier)
            await database.settings.insert_one({
                "id": "platform", "fee_type": "percent", "fee_value": 3,
                "fee_payer": "supplier", "issuer_confirmed": True,
                "issuer_name": "Integration issuer", "issuer_tax_id": "integration-test",
                "issuer_iban": "GE01ZZ0000000000000000",
            })
            await database.orders.insert_many([{
                "id": uuid.uuid4().hex, "order_no": f"ORD-{index}", "supplier_id": supplier_id,
                "status": "Delivered", "total": 100, "service_fee": 3, "items": [],
                "delivered_at": datetime.now(timezone.utc).isoformat(),
            } for index in range(server.MAX_INVOICE_LINES + 1)])
            with pytest.raises(server.HTTPException) as error:
                await server.do_generate_invoices(supplier_id=supplier_id)
            assert error.value.status_code == 413
            assert await database.orders.count_documents({"invoice_id": {"$exists": True}}) == 0
            assert await database.invoices.count_documents({}) == 0
            assert await database.commission_ledger.count_documents({}) == 0

            await database.orders.delete_many({})
            await database.orders.insert_one({
                "id": uuid.uuid4().hex, "order_no": "ORD-LARGE", "supplier_id": supplier_id,
                "status": "Delivered", "total": 100, "service_fee": 3, "items": [],
                "notes": "x" * server.MAX_INVOICE_SOURCE_BYTES,
            })
            with pytest.raises(server.HTTPException) as error:
                await server.do_generate_invoices(supplier_id=supplier_id)
            assert error.value.status_code == 413
            assert await database.orders.count_documents({"invoice_id": {"$exists": True}}) == 0
            assert await database.invoices.count_documents({}) == 0

            await database.orders.delete_many({})
            await database.orders.insert_one({
                "id": uuid.uuid4().hex, "order_no": "ORD-CREDIT-LIMIT", "supplier_id": supplier_id,
                "status": "Delivered", "total": 100, "service_fee": 3, "items": [],
            })
            await database.commission_ledger.insert_many([{
                "id": uuid.uuid4().hex, "supplier_id": supplier_id, "type": "credit",
                "settlement_status": "pending", "remaining_amount": 1,
                "available_period": "2020-01", "created_at": f"2020-01-01T00:00:00.{index:06d}Z",
            } for index in range(server.MAX_INVOICE_LINES + 1)])
            with pytest.raises(server.HTTPException) as error:
                await server.do_generate_invoices(supplier_id=supplier_id)
            assert error.value.status_code == 413
            assert await database.orders.count_documents({"invoice_id": {"$exists": True}}) == 0
            assert await database.commission_ledger.count_documents({"settlement_status": "pending"}) == 501
            assert await database.invoices.count_documents({}) == 0

            server._check_invoice_lines([{"order_no": "ORD"}] * server.MAX_INVOICE_LINES)
            with pytest.raises(server.HTTPException) as error:
                server._check_invoice_lines([{"order_no": "ORD"}] * (server.MAX_INVOICE_LINES + 1))
            assert error.value.status_code == 413
            empty_line_size = len(server.BSON.encode({"description": ""}))
            max_line = {"description": "x" * (server.MAX_INVOICE_LINE_BYTES - empty_line_size)}
            server._check_invoice_lines([max_line])
            with pytest.raises(server.HTTPException) as error:
                server._check_invoice_lines([{"description": max_line["description"] + "x"}])
            assert error.value.status_code == 413

            invoice_id = uuid.uuid4().hex
            await database.invoices.insert_one({
                "id": invoice_id, "supplier_id": supplier_id, "line_storage": "separate",
                "line_item_count": server.MAX_INVOICE_LINES + 1,
            })
            with pytest.raises(server.HTTPException) as error:
                await server.invoice_pdf(invoice_id, user=supplier)
            assert error.value.status_code == 413
            await database.invoices.update_one({"id": invoice_id}, {"$set": {"line_item_count": 1}})
            await database.invoice_line_items.insert_one({
                "invoice_id": invoice_id, "position": 0, "description": "x" * server.MAX_INVOICE_LINE_BYTES,
            })
            with pytest.raises(server.HTTPException) as error:
                await server.invoice_pdf(invoice_id, user=supplier)
            assert error.value.status_code == 413
            page = await server.invoice_lines(invoice_id, limit=1, skip=0, user=supplier)
            assert len(page["items"]) == 1
            assert len(page["items"][0]["description"]) == server.MAX_INVOICE_LINE_BYTES

            legacy_id = uuid.uuid4().hex
            await database.invoices.insert_one({
                "id": legacy_id, "supplier_id": supplier_id,
                "line_items": [{"order_no": str(i)} for i in range(server.MAX_INVOICE_LINES + 1)],
            })
            with pytest.raises(server.HTTPException) as error:
                await server.invoice_pdf(legacy_id, user=supplier)
            assert error.value.status_code == 413
        finally:
            try:
                for name in collections:
                    await database.drop_collection(name)
                assert not await database.list_collection_names()
            finally:
                server.db, server.client = previous_db, previous_client
                test_client.close()

    asyncio.run(run())
