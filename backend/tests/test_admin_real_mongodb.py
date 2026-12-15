import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
import pytest
from motor.motor_asyncio import AsyncIOMotorClient

import server
from conftest import validate_temporary_database


@pytest.mark.skipif(
    os.environ.get("ADMIN_REAL_MONGO_TESTS") != "1",
    reason="Requires an explicitly configured isolated local MongoDB replica set.",
)
def test_admin_workflow_with_isolated_mongodb(monkeypatch):
    uri = os.environ.get("ADMIN_TEST_MONGO_URL", "")
    parsed = urlparse(uri)
    if parsed.scheme != "mongodb" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        pytest.fail("ADMIN_TEST_MONGO_URL must explicitly point to an isolated loopback MongoDB replica set.")

    async def run():
        mongo = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=5000)
        name = f"admin_workflow_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "admin_workflow_test_")
        database = mongo[name]
        email_events = []
        delivery_ok = {"value": True}

        async def record_email(**kwargs):
            email_events.append(kwargs)
            return delivery_ok["value"]

        async def record_status_email(**kwargs):
            return await record_email(**kwargs), "test delivery"

        monkeypatch.setattr(server, "client", mongo)
        monkeypatch.setattr(server, "db", database)
        monkeypatch.setattr(server, "audit_db", None)
        monkeypatch.setattr(server, "gen_otp", lambda: "123456")
        monkeypatch.setattr(server, "try_send_email", record_email)
        monkeypatch.setattr(server.web_push, "schedule", lambda *_args, **_kwargs: None)
        try:
            info = await mongo.admin.command("hello")
            assert info.get("setName"), "A replica set is required for transactional audit verification."
            admin = {"id": "admin", "role": "admin", "status": "active", "email_verified": True}
            await database.users.insert_one(admin)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as api:
                admin_headers = {"Authorization": f"Bearer {server.create_token('admin', admin)}"}
                ids = {}
                for role in ("retailer", "supplier"):
                    email = f"{role}@example.com"
                    payload = {
                        "email": email, "password": "valid-password-123", "name": role,
                        "role": role, "business_name": role, "identification_number": "123456789",
                        "iban": "GE29NB0000000101904917", "vat_registered": False,
                        "accept_terms": True, "accept_distributor_agreement": role == "supplier",
                    }
                    registered = await api.post("/api/auth/register", json=payload)
                    assert registered.status_code == 200, registered.text
                    verified = await api.post("/api/auth/verify-otp", json={"email": email, "code": "123456"})
                    assert verified.status_code == 200 and "token" not in verified.json()
                    account = await database.users.find_one({"email": email})
                    ids[role] = account["id"]
                    assert account["status"] == "pending" and account["email_verified"] is True
                    login = await api.post("/api/auth/login", json={"email": email, "password": payload["password"]})
                    assert login.status_code == 403
                    notices = await api.post("/api/auth/account-notifications", json={
                        "email": email, "password": payload["password"],
                    })
                    assert notices.status_code == 200 and "token" not in notices.json()
                    forbidden = await api.get("/api/admin/users", headers={
                        "Authorization": f"Bearer {server.create_token(ids[role])}",
                    })
                    assert forbidden.status_code == 403

                async def change(role, status, reason=""):
                    response = await api.put(
                        f"/api/admin/users/{ids[role]}/status",
                        json={"status": status, "reason": reason}, headers=admin_headers,
                    )
                    assert response.status_code == 200, response.text
                    assert response.json()["email_status"] == "pending"
                    assert await server.account_email_outbox.deliver_one(database, record_status_email)

                await change("supplier", "rejected", "Missing document GE29NB0000000101904917")
                rejection_event = await database.admin_audit_logs.find_one({"action": "account_status_rejected"})
                assert "GE29NB0000000101904917" not in str(rejection_event)
                rejected_account = await database.users.find_one({"id": ids["supplier"]})
                assert "GE29NB0000000101904917" not in str(rejected_account["account_status_history"])
                await change("supplier", "pending_info", "Provide document")
                await change("supplier", "active")
                await change("retailer", "active")
                await change("retailer", "suspended", "Review")
                suspended = await api.post("/api/auth/login", json={
                    "email": "retailer@example.com", "password": "valid-password-123",
                })
                assert suspended.status_code == 403
                suspended_notices = await api.post("/api/auth/account-notifications", json={
                    "email": "retailer@example.com", "password": "valid-password-123",
                })
                assert suspended_notices.status_code == 200
                assert len(suspended_notices.json()["notifications"]) == 2
                await change("retailer", "active")
                active = await api.post("/api/auth/login", json={
                    "email": "retailer@example.com", "password": "valid-password-123",
                })
                assert active.status_code == 200
                await database.store_distributor_connections.insert_one({
                    "id": "connection", "store_id": ids["retailer"], "distributor_id": ids["supplier"],
                    "status": "APPROVED",
                })
                await database.credit_terms.insert_one({
                    "supplier_id": ids["supplier"], "retailer_id": ids["retailer"],
                    "credit_limit": 100, "payment_due_days": 14,
                })
                await database.products.insert_one({
                    "id": "product", "supplier_id": ids["supplier"], "name": "Product",
                })
                await database.orders.insert_one({
                    "id": "order", "supplier_id": ids["supplier"], "retailer_id": ids["retailer"],
                    "status": "Delivered", "created_at": "2026-01-02T00:00:00+00:00",
                    "total": 100, "amount_paid": 20, "service_fee": 5, "items": [],
                })
                commission = await api.put(
                    f"/api/admin/users/{ids['supplier']}/commission", headers=admin_headers,
                    json={"enabled": True, "customCommissionType": "percent",
                          "customCommissionValue": 2, "commissionPayer": "supplier"},
                )
                assert commission.status_code == 200, commission.text
                assert (await database.orders.find_one({"id": "order"}))["service_fee"] == 5
                assert await database.financial_audit_logs.count_documents({
                    "action": "supplier_commission_rate_changed",
                }) == 1
                for role in ("supplier", "retailer"):
                    overview = await api.get(f"/api/admin/users/{ids[role]}/overview", headers=admin_headers)
                    assert overview.status_code == 200, overview.text
                    body = overview.json()
                    assert body["user"]["iban"] != "GE29NB0000000101904917"
                    assert body["user"]["iban"].endswith("4917")
                    assert body["summary"]["sales"] == 100
                    assert body["summary"]["outstanding_order_balance_all_time"] == 80
                    assert body["connections"][0]["credit_terms"]["credit_limit"] == 100
                    if role == "supplier":
                        assert body["billing"]["rate"] == 2
                        assert body["summary"]["delivered_commission"] == 5
                listed = await api.get("/api/admin/users", headers=admin_headers)
                assert all(row.get("iban") != "GE29NB0000000101904917" for row in listed.json())
                dashboard = await api.get("/api/admin/dashboard-summary", headers=admin_headers)
                assert dashboard.status_code == 200, dashboard.text
                assert dashboard.json()["sales"] == 100
                assert dashboard.json()["delivered_commission"] == 5
                assert await database.admin_audit_logs.count_documents({}) == 6
                assert await database.notifications.count_documents({"type": "account"}) == 6
                assert len([event for event in email_events if event.get("idempotency_key")]) == 6
                profile_update = await api.put(
                    f"/api/admin/users/{ids['retailer']}/profile",
                    json={"admin_note": "Reviewed", "special_terms": "Agreement"},
                    headers=admin_headers,
                )
                assert profile_update.status_code == 200, profile_update.text
                profile_event = await database.admin_audit_logs.find_one({"action": "account_profile_updated"})
                assert profile_event["changed_fields"] == ["admin_note", "special_terms"]
                assert "Reviewed" not in str(profile_event)
                activity = await database.account_activity.find({"target_user_id": ids["retailer"]}).to_list(None)
                assert {"registered", "login_denied_inactive", "account_notifications_viewed",
                        "account_status_suspended", "admin_profile_updated"} <= {event["action"] for event in activity}
                assert all("valid-password-123" not in str(event) and "GE29NB0000000101904917" not in str(event)
                           for event in activity)
                assert await database.account_activity.count_documents({
                    "target_user_id": ids["supplier"], "action": "commission_changed",
                }) == 1
                supplier_headers = {"Authorization": f"Bearer {server.create_token(ids['supplier'])}"}
                await database.command("collMod", "account_activity", validator={"action": {"$exists": False}})
                try:
                    failed_product = await api.post("/api/products", headers=supplier_headers, json={
                        "name": "Rollback product", "category": "Groceries",
                        "price_per_unit": 1, "stock": 1, "moq": 1,
                    })
                    assert failed_product.status_code == 503, failed_product.text
                    assert not await database.products.find_one({"name": "Rollback product"})
                finally:
                    await database.command("collMod", "account_activity", validator={})
                created_product = await api.post("/api/products", headers=supplier_headers, json={
                    "name": "Audited product", "category": "Groceries",
                    "price_per_unit": 1, "stock": 1, "moq": 1,
                })
                assert created_product.status_code == 200, created_product.text
                assert await database.account_activity.find_one({
                    "entity_id": created_product.json()["id"], "action": "product_created",
                })
                own_profile = await api.get("/api/auth/me", headers={
                    "Authorization": f"Bearer {active.json()['token']}",
                })
                assert own_profile.status_code == 200 and "admin_note" not in own_profile.json()
                delivery_ok["value"] = False
                failed_email = await api.put(
                    f"/api/admin/users/{ids['supplier']}/status",
                    json={"status": "blocked", "reason": "Review"}, headers=admin_headers,
                )
                assert failed_email.status_code == 200 and failed_email.json()["email_status"] == "pending"
                now = datetime.now(timezone.utc)
                for seconds in (1, 61, 361, 1261, 4861):
                    assert await server.account_email_outbox.deliver_one(
                        database, record_status_email, now + timedelta(seconds=seconds),
                    )
                assert await database.account_email_outbox.count_documents({
                    "user_id": ids["supplier"], "status": "failed", "attempts": 5,
                }) == 1
                await database.command("collMod", "admin_audit_logs", validator={"action": {"$exists": False}})
                failed = await api.put(
                    f"/api/admin/users/{ids['retailer']}/status",
                    json={"status": "suspended", "reason": "Audit failure test"}, headers=admin_headers,
                )
                assert failed.status_code == 503
                assert (await database.users.find_one({"id": ids["retailer"]}))["status"] == "active"
                assert await database.notifications.count_documents({"type": "account"}) == 7
                failed_delete = await api.delete(f"/api/admin/users/{ids['retailer']}", headers=admin_headers)
                assert failed_delete.status_code == 503
                assert await database.users.find_one({"id": ids["retailer"]})
                assert not await database.account_activity.find_one({
                    "target_user_id": ids["retailer"], "action": "account_deleted",
                })
                previous_settings = await database.settings.find_one({"id": "platform"})
                failed_settings = await api.put("/api/admin/settings", headers=admin_headers, json={"fee_value": 7})
                assert failed_settings.status_code == 503
                assert await database.settings.find_one({"id": "platform"}) == previous_settings
                await database.command("collMod", "admin_audit_logs", validator={})
                updated_settings = await api.put("/api/admin/settings", headers=admin_headers, json={
                    "fee_value": 7, "payment_secret": "local-test-secret",
                })
                assert updated_settings.status_code == 200, updated_settings.text
                settings_event = await database.admin_audit_logs.find_one({"action": "platform_settings_updated"})
                assert "fee_value" in settings_event["changed_fields"]
                assert "local-test-secret" not in str(settings_event)
                assert await database.account_activity.find_one({
                    "target_user_id": "admin", "action": "platform_settings_updated",
                })
                deleted = await api.delete(f"/api/admin/users/{ids['retailer']}", headers=admin_headers)
                assert deleted.status_code == 200
                assert not await database.users.find_one({"id": ids["retailer"]})
                assert await database.admin_audit_logs.find_one({
                    "target_user_id": ids["retailer"], "action": "account_deleted",
                })
                assert await database.account_activity.find_one({
                    "target_user_id": ids["retailer"], "action": "account_deleted",
                })
                second_admin = {"id": "admin-2", "role": "admin", "status": "active", "email_verified": True}
                await database.users.insert_one(second_admin)
                second_headers = {"Authorization": f"Bearer {server.create_token('admin-2', second_admin)}"}
                concurrent_deletions = await asyncio.gather(
                    api.delete("/api/admin/users/admin-2", headers=admin_headers),
                    api.delete("/api/admin/users/admin", headers=second_headers),
                )
                assert sum(response.status_code == 200 for response in concurrent_deletions) == 1
                assert all(response.status_code in (200, 400, 403, 404, 503)
                           for response in concurrent_deletions)
                assert await database.users.count_documents({"role": "admin"}) == 1
        finally:
            await mongo.drop_database(name)
            mongo.close()

    asyncio.run(run())
