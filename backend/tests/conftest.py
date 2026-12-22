import os
import ipaddress
import re
from urllib.parse import parse_qsl, urlsplit

import pytest


def _validate_loopback_url(uri, schemes, label):
    try:
        parsed = urlsplit(uri)
        host = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port
    except ValueError as error:
        raise ValueError(f"{label} must use a numeric loopback address and valid port.") from error
    if (parsed.scheme not in schemes or not host.is_loopback or not port or parsed.username is not None
            or parsed.password is not None or "," in parsed.netloc or parsed.fragment):
        raise ValueError(f"{label} must use a single numeric loopback address without credentials.")
    return parsed


def _validate_mongo_url(uri, label):
    parsed = _validate_loopback_url(uri, {"mongodb"}, label)
    if parsed.path not in ("", "/"):
        raise ValueError(f"{label} must not select a database in the URI.")
    pairs = [(key.lower(), value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)]
    options = dict(pairs)
    if (len(options) != len(pairs) or set(options) - {"replicaset", "directconnection"}
            or options.get("directconnection") != "true"):
        raise ValueError(f"{label} must use directConnection=true and only approved URI options.")


def validate_temporary_database(name, prefix):
    if not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}", name):
        raise ValueError("Cleanup requires a freshly generated test database name.")


def validate_test_environment(env):
    if env.get("APP_ENV") != "test":
        raise ValueError("APP_ENV must be explicitly set to test.")
    if not env.get("MONGO_URL"):
        raise ValueError("MONGO_URL must explicitly name an isolated loopback MongoDB.")
    _validate_mongo_url(env["MONGO_URL"], "MONGO_URL")
    if not re.fullmatch(r"distro_test_[0-9a-f]{32}", env.get("DB_NAME", "")):
        raise ValueError("DB_NAME must be distro_test_ followed by a fresh UUID hex value.")
    if not env.get("MONGO_AUDIT_URL") and env.get("TEST_AUDIT_DISABLED") != "1":
        raise ValueError("Set TEST_AUDIT_DISABLED=1 or provide an isolated MONGO_AUDIT_URL.")
    if env.get("MONGO_AUDIT_URL"):
        _validate_mongo_url(env["MONGO_AUDIT_URL"], "MONGO_AUDIT_URL")
        if not re.fullmatch(r"distro_test_[0-9a-f]{32}", env.get("AUDIT_DB_NAME", "")):
            raise ValueError("AUDIT_DB_NAME must identify a dedicated distro_test_ UUID database.")
    if env.get("ADMIN_REAL_MONGO_TESTS") == "1":
        _validate_mongo_url(env.get("ADMIN_TEST_MONGO_URL", ""), "ADMIN_TEST_MONGO_URL")
    if env.get("RUN_LIVE_API_TESTS") == "1":
        if env.get("ISOLATED_LIVE_API_CONFIRMED") != "1":
            raise ValueError("Live API tests require explicit isolated-service confirmation.")
        _validate_loopback_url(env.get("REACT_APP_BACKEND_URL", ""), {"http", "https"}, "REACT_APP_BACKEND_URL")


def pytest_configure(config):
    try:
        validate_test_environment(os.environ)
    except ValueError as error:
        raise pytest.UsageError(str(error)) from error
    if os.environ.get("TEST_AUDIT_DISABLED") == "1" and not os.environ.get("MONGO_AUDIT_URL"):
        os.environ["MONGO_AUDIT_URL"] = ""


@pytest.fixture(autouse=True)
def _no_real_image_uploads(monkeypatch):
    # backend/.env is loaded on import; tests must never upload to a real Cloudinary account.
    for name in ("CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def mock_guarded_order_insert(monkeypatch):
    def install(database):
        import server

        async def insert(orders, reconciliation=None, stock_lines=None, notifications=None):
            for supplier_id in {order["supplier_id"] for order in orders}:
                supplier = await database.users.find_one({"id": supplier_id, "role": "supplier"})
                if not supplier or supplier.get("status") == "suspended" or supplier.get("billing_frozen"):
                    raise server.HTTPException(403, "Distributor ordering is temporarily suspended.")
            for notice in notifications or []:
                await server.notify(
                    notice["supplier_id"], notice["text"], "order", order_id=notice["order_id"],
                    session=None, schedule_push=False,
                )
            await database.orders.insert_many([dict(order) for order in orders])
            if reconciliation is not None:
                await database.checkout_reconciliations.insert_one(dict(reconciliation))
            return []

        monkeypatch.setattr(server, "_insert_orders_with_suspension_guard", insert)
    return install
