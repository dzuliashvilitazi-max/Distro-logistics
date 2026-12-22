import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server


@pytest.fixture
def database(monkeypatch):
    database = AsyncMongoMockClient()["admin_approval_regressions"]
    monkeypatch.setattr(server, "db", database)
    return database


def test_suspending_business_prevents_staff_api_access(database):
    async def setup():
        await database.users.insert_many([
            {"id": "owner", "role": "retailer", "status": "suspended"},
            {"id": "staff", "role": "retailer", "retailer_id": "owner", "status": "active"},
        ])

    asyncio.run(setup())
    token = server.create_token("staff")
    response = TestClient(server.app).get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 403


def test_suspended_distributor_owner_can_log_in_and_access_dashboard(database):
    async def setup():
        await database.users.insert_one({
            "id": "supplier", "role": "supplier", "status": "suspended", "active": False,
            "email": "supplier@example.com", "email_verified": True,
            "password_hash": server.hash_password("correct-password"),
        })

    asyncio.run(setup())
    api = TestClient(server.app)
    response = api.post("/api/auth/login", json={
        "email": "supplier@example.com", "password": "correct-password",
    })
    assert response.status_code == 200
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    me = api.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["status"] == "suspended"
    assert api.get("/api/analytics/supplier", headers=headers).status_code == 200


def test_suspended_supplier_staff_cannot_log_in(database):
    async def setup():
        await database.users.insert_many([
            {"id": "owner", "role": "supplier", "status": "active"},
            {"id": "staff", "role": "supplier", "supplier_id": "owner",
             "status": "suspended", "active": False},
        ])

    asyncio.run(setup())
    response = TestClient(server.app).get(
        "/api/auth/me", headers={"Authorization": f"Bearer {server.create_token('staff')}"},
    )
    assert response.status_code == 403


def test_legacy_business_without_status_keeps_staff_access(database):
    async def setup():
        await database.users.insert_many([
            {"id": "owner", "role": "retailer"},
            {"id": "staff", "role": "retailer", "retailer_id": "owner", "status": "active"},
        ])

    asyncio.run(setup())
    response = TestClient(server.app).get(
        "/api/auth/me", headers={"Authorization": f"Bearer {server.create_token('staff')}"},
    )
    assert response.status_code == 200


@pytest.mark.parametrize("role", ["retailer", "supplier"])
def test_pending_email_verification_does_not_issue_access_token(database, role):
    async def setup():
        await database.users.insert_one({
            "id": "new", "email": "new@example.com", "role": role, "status": "pending", "business_name": "New",
        })
        await database.email_otps.insert_one({
            "email": "new@example.com", "code_hash": server.hash_otp("123456"), "attempts": 0,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        })

    asyncio.run(setup())
    response = TestClient(server.app).post("/api/auth/verify-otp", json={"email": "new@example.com", "code": "123456"})
    assert response.status_code == 200
    assert response.json()["approval_pending"] is True
    assert "token" not in response.json()
    assert TestClient(server.app).get(
        "/api/auth/me", headers={"Authorization": f"Bearer {server.create_token('new')}"},
    ).status_code == 403


def test_rejection_requires_reason_and_non_admin_cannot_change_status(database):
    async def setup():
        await database.users.insert_many([
            {"id": "admin", "role": "admin", "status": "active"},
            {"id": "store", "role": "retailer", "status": "active"},
        ])

    asyncio.run(setup())
    client = TestClient(server.app)
    admin = {"Authorization": f"Bearer {server.create_token('admin')}"}
    store = {"Authorization": f"Bearer {server.create_token('store')}"}
    assert client.put("/api/admin/users/store/status", json={"status": "rejected"}, headers=admin).status_code == 422
    assert client.put("/api/admin/users/store/status", json={"status": "active"}, headers=store).status_code == 403


def test_admin_notes_are_excluded_from_account_responses(database):
    async def setup():
        await database.users.insert_one({
            "id": "supplier", "role": "supplier", "status": "active", "admin_note": "private",
            "account_status_history": [{"changed_by": "admin"}],
        })

    asyncio.run(setup())
    response = TestClient(server.app).get(
        "/api/auth/me", headers={"Authorization": f"Bearer {server.create_token('supplier')}"},
    )
    assert response.status_code == 200
    assert "admin_note" not in response.json()
    assert "account_status_history" not in response.json()


def test_distributor_metrics_use_recorded_order_fee_and_net_returns(database):
    async def setup():
        await database.users.insert_many([
            {"id": "admin", "role": "admin", "status": "active"},
            {"id": "supplier", "role": "supplier", "status": "active"},
        ])
        await database.orders.insert_many([
            {"id": "one", "supplier_id": "supplier", "status": "Delivered", "total": 100,
             "service_fee": 5, "items": [{"returned_quantity": 1, "unit_price": 20}]},
            {"id": "two", "supplier_id": "supplier", "status": "Cancelled", "total": 100, "service_fee": 5},
        ])

    asyncio.run(setup())
    response = TestClient(server.app).get(
        "/api/admin/distributors/supplier", headers={"Authorization": f"Bearer {server.create_token('admin')}"},
    )
    assert response.status_code == 200
    financial = response.json()["financial"]
    assert financial["total_sales"] == 80
    assert financial["commission_accrued"] == 4
    assert financial["average_order_value"] == 80


def test_admin_access_helper_rejects_missing_business(database):
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.ensure_account_access({
            "id": "staff", "role": "supplier", "supplier_id": "missing", "status": "active",
        }))
    assert error.value.status_code == 403


@pytest.mark.parametrize("status", ["pending", "pending_info", "rejected", "suspended", "blocked"])
def test_restricted_account_notifications_require_credentials_and_stay_scoped(database, status):
    async def setup():
        await database.users.insert_one({
            "id": "owner", "email": "owner@example.com", "role": "retailer", "status": status,
            "email_verified": True, "password_hash": server.hash_password("correct-password"),
        })
        await database.notifications.insert_many([
            {"id": "own", "user_id": "owner", "type": "account", "text": "Status changed", "created_at": "2"},
            {"id": "other", "user_id": "other", "type": "account", "text": "Private", "created_at": "3"},
            {"id": "order", "user_id": "owner", "type": "order", "text": "Order", "created_at": "1"},
        ])
    asyncio.run(setup())
    api = TestClient(server.app)
    assert api.post("/api/auth/account-notifications", json={
        "email": "owner@example.com", "password": "wrong-password",
    }).status_code == 401
    result = api.post("/api/auth/account-notifications", json={
        "email": "owner@example.com", "password": "correct-password", "user_id": "other",
    })
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert [row["id"] for row in result.json()["notifications"]] == ["own"]
    assert "token" not in result.json()
    token = {"Authorization": f"Bearer {server.create_token('owner')}"}
    for path in ("/api/auth/me", "/api/orders", "/api/notifications"):
        assert api.get(path, headers=token).status_code == 403
