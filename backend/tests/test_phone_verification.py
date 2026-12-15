from types import SimpleNamespace
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class MemoryCollection:
    def __init__(self):
        self.rows = []

    async def find_one(self, query, projection=None):
        return next((dict(row) for row in self.rows if all(row.get(key) == value for key, value in query.items())), None)

    async def insert_one(self, document):
        self.rows.append(dict(document))
        return SimpleNamespace(inserted_id=document.get("id"))


@pytest.fixture
def auth_client(monkeypatch):
    database = SimpleNamespace(
        users=MemoryCollection(),
        terms_acceptances=MemoryCollection(),
        store_branches=MemoryCollection(),
        account_activity=MemoryCollection(),
    )
    issued_emails = []

    async def no_op(*args, **kwargs):
        return None

    async def issue_email_otp(email, name):
        issued_emails.append(email)

    monkeypatch.setattr(server, "db", database)
    monkeypatch.setattr(server, "issue_otp", issue_email_otp)
    monkeypatch.setattr(server, "_ensure_admin_contacts", no_op)
    monkeypatch.setattr(server, "is_disposable_email", lambda _email: False)
    return TestClient(server.app), database, issued_emails


def _registration_payload(email, **overrides):
    return {
        "email": email,
        "password": "valid-password-123",
        "name": "Email Verified User",
        "business_name": "Email Verified Store",
        "role": "retailer",
        "identification_number": "12345678901",
        "iban": "GE29NB0000000101904917",
        "vat_registered": False,
        "accept_terms": True,
        **overrides,
    }


def test_legacy_phone_otp_endpoints_do_not_claim_verification(auth_client):
    client, _database, _issued_emails = auth_client

    requested = client.post("/api/phone-otp")
    verified = client.post("/api/verify-otp")

    assert requested.status_code == 410
    assert requested.json()["detail"]["code"] == "PHONE_OTP_UNAVAILABLE"
    assert verified.status_code == 410
    assert verified.json()["detail"]["code"] == "PHONE_OTP_UNAVAILABLE"


def test_registration_without_phone_uses_email_verification_only(auth_client):
    client, database, issued_emails = auth_client

    response = client.post("/api/auth/register", json=_registration_payload("no-phone@example.com"))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "verification_required": True, "email": "no-phone@example.com", "email_sent": False,
    }
    account = database.users.rows[0]
    assert account["phone"] == ""
    assert "phone_verified" not in account
    assert issued_emails == ["no-phone@example.com"]


def test_registration_with_optional_phone_does_not_require_phone_verification(auth_client):
    client, database, issued_emails = auth_client

    response = client.post("/api/auth/register", json=_registration_payload(
        "with-phone@example.com", phone="+995555112233",
    ))

    assert response.status_code == 200, response.text
    assert database.users.rows[0]["phone"] == "+995555112233"
    assert issued_emails == ["with-phone@example.com"]


def test_missing_email_verified_flag_does_not_bypass_verification(auth_client, monkeypatch):
    client, database, _issued_emails = auth_client
    monkeypatch.setattr(server.login_throttle, "config", lambda: {"enabled": False, "proxy_hops": 0})
    registration = client.post("/api/auth/register", json=_registration_payload("legacy@example.com"))
    assert registration.status_code == 200
    database.users.rows[0].pop("email_verified", None)

    login = client.post("/api/auth/login", json={
        "email": "legacy@example.com", "password": "valid-password-123",
    })

    assert login.status_code == 503
    assert "Verification email could not be sent" in login.json()["detail"]


@pytest.mark.parametrize("role", ["retailer", "supplier"])
@pytest.mark.parametrize("iban", [None, "GE29NB0000000101904918"])
def test_registration_rejects_missing_or_invalid_iban(auth_client, role, iban):
    client, database, _issued_emails = auth_client
    payload = _registration_payload(f"{role}-{iban is not None}@example.com", role=role)
    if iban is None:
        payload.pop("iban")
    else:
        payload["iban"] = iban

    response = client.post("/api/auth/register", json=payload)

    assert response.status_code == 422
    assert database.users.rows == []
