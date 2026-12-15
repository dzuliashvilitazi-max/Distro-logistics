import asyncio
import re

from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import server


def test_all_admin_routes_reject_anonymous_and_non_admin_users(monkeypatch):
    database = AsyncMongoMockClient()["admin_endpoint_security"]
    monkeypatch.setattr(server, "db", database)
    asyncio.run(database.users.insert_one({
        "id": "retailer", "role": "retailer", "status": "active", "email_verified": True,
    }))
    api = TestClient(server.app)
    token = {"Authorization": f"Bearer {server.create_token('retailer')}"}
    routes = [
        route for route in server.api.routes
        if route.path.startswith("/admin/") or route.path == "/analytics/admin"
        or route.path == "/export-financials"
    ]
    assert routes
    for route in routes:
        path = "/api" + re.sub(r"\{[^}]+\}", "test-id", route.path)
        for method in route.methods:
            anonymous = api.request(method, path, json={})
            non_admin = api.request(method, path, json={}, headers=token)
            assert anonymous.status_code == 401, (method, path, anonymous.status_code)
            assert non_admin.status_code == 403, (method, path, non_admin.status_code)


def test_inactive_admin_cannot_reuse_existing_access_token(monkeypatch):
    database = AsyncMongoMockClient()["inactive_admin_security"]
    monkeypatch.setattr(server, "db", database)
    asyncio.run(database.users.insert_one({
        "id": "admin", "role": "admin", "status": "suspended", "active": False,
    }))
    headers = {"Authorization": f"Bearer {server.create_token('admin')}"}
    assert TestClient(server.app).get("/api/admin/users", headers=headers).status_code == 403
