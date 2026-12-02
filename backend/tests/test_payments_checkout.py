"""Integration tests for card checkout, distributor commission invoices, and payment history."""
import os
import secrets
from datetime import datetime
import pytest
import requests

BASE_URL = (os.environ.get('REACT_APP_BACKEND_URL') or '').rstrip('/')
if not BASE_URL:
    with open('/app/frontend/.env') as f:
        for line in f:
            if line.startswith('REACT_APP_BACKEND_URL='):
                BASE_URL = line.split('=', 1)[1].strip().rstrip('/')
API = f"{BASE_URL}/api"

WEBHOOK_CRON_SECRET = ""
with open('/app/backend/.env') as f:
    for line in f:
        if line.startswith('WEBHOOK_CRON_SECRET='):
            WEBHOOK_CRON_SECRET = line.split('=', 1)[1].strip().strip('"').strip("'")

ADMIN = ("mgv67mk2j5@privaterelay.appleid.com", "Admin@123")
RETAILER = ("cornerstore@distro.com", "Password@123")
RETAILER2 = ("freshmart@distro.com", "Password@123")
SUPPLIER_METRO = ("metro@distro.com", "Password@123")
SUPPLIER_SNACK = ("snacknation@distro.com", "Password@123")

def _luhn_valid(number):
    digits = [int(value) for value in number]
    checksum = 0
    parity = len(digits) % 2
    for index, digit in enumerate(digits):
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


def _generated_card_number():
    prefix = "4" + "".join(str(secrets.randbelow(10)) for _ in range(14))
    return next(prefix + str(check_digit) for check_digit in range(10) if _luhn_valid(prefix + str(check_digit)))


CARD_NUMBER = _generated_card_number()
CARD_EXPIRY = f"{datetime.now().month:02d}/{(datetime.now().year + 2) % 100:02d}"
VALID_CARD = {"number": CARD_NUMBER, "exp": CARD_EXPIRY, "cvc": "123", "name": "Test User"}
BAD_LUHN = {**VALID_CARD, "number": CARD_NUMBER[:-1] + str((int(CARD_NUMBER[-1]) + 1) % 10)}


def _login(e, p):
    r = requests.post(f"{API}/auth/login", json={"email": e, "password": p}, timeout=30)
    assert r.status_code == 200, r.text
    return r.json()


def _h(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture(scope="module")
def ctx():
    return {
        "admin": _login(*ADMIN),
        "retailer": _login(*RETAILER),
        "retailer2": _login(*RETAILER2),
        "metro": _login(*SUPPLIER_METRO),
        "snack": _login(*SUPPLIER_SNACK),
    }


# ---------- Card CRUD / validation ----------

class TestCardCRUD:
    def test_invalid_luhn_returns_400(self, ctx):
        r = requests.post(f"{API}/payments/cards", json=BAD_LUHN, headers=_h(ctx["retailer2"]["token"]))
        assert r.status_code == 400, r.text

    def test_add_valid_card_returns_card_metadata(self, ctx):
        r = requests.post(f"{API}/payments/cards", json=VALID_CARD, headers=_h(ctx["retailer2"]["token"]))
        assert r.status_code == 200, r.text
        card = r.json()["card"]
        assert card["brand"] == "visa"
        assert card["last4"] == CARD_NUMBER[-4:]
        assert card["exp"] == CARD_EXPIRY
        assert card["verified"] is True
        # No raw PAN/CVC
        assert "number" not in card and "cvc" not in card and "card_token" not in card

    def test_get_card_returns_only_current_user_card(self, ctx):
        r = requests.get(f"{API}/payments/cards", headers=_h(ctx["retailer2"]["token"]))
        assert r.status_code == 200
        card = r.json()["card"]
        assert card and card["last4"] == CARD_NUMBER[-4:] and card["verified"] is True

    def test_delete_card_clears_it(self, ctx):
        r = requests.delete(f"{API}/payments/cards", headers=_h(ctx["retailer2"]["token"]))
        assert r.status_code == 200
        g = requests.get(f"{API}/payments/cards", headers=_h(ctx["retailer2"]["token"]))
        assert g.status_code == 200
        assert g.json()["card"] is None

    def test_expired_card_rejected(self, ctx):
        r = requests.post(f"{API}/payments/cards",
                          json={"number": CARD_NUMBER, "exp": "01/20", "cvc": "123"},
                          headers=_h(ctx["retailer2"]["token"]))
        assert r.status_code == 400

    def test_bad_cvc_rejected(self, ctx):
        r = requests.post(f"{API}/payments/cards",
                          json={"number": CARD_NUMBER, "exp": CARD_EXPIRY, "cvc": "1"},
                          headers=_h(ctx["retailer2"]["token"]))
        assert r.status_code == 400


# ---------- Online checkout + split ----------

def _get_metro_product():
    prods = requests.get(f"{API}/products").json()
    metro_id = None
    users = requests.get(f"{API}/products").json()
    for p in prods:
        if "metro" in (p.get("supplier_name") or "").lower() and p["stock"] > p["moq"]:
            return p
    # fallback: any product
    return next(p for p in prods if p["stock"] > p["moq"])


def _place_order(retailer_token, product, payment_method="cash"):
    payload = {
        "items": [{"product_id": product["id"], "name": product["name"], "image": product.get("image", ""),
                   "supplier_id": product["supplier_id"], "quantity": product["moq"],
                   "unit_price": product["price_per_unit"]}],
        "delivery_address": "TEST online checkout",
        "notes": "TEST",
        "delivery_window": "9am - 12pm",
        "payment_method": payment_method,
    }
    return requests.post(f"{API}/orders", json=payload, headers=_h(retailer_token))


class TestOnlineCheckout:
    def test_simulator_only_online_method_is_rejected(self, ctx):
        prod = _get_metro_product()
        r = _place_order(ctx["retailer2"]["token"], prod, payment_method="online")
        assert r.status_code == 400, r.text

    def test_retailer_cannot_see_payouts(self, ctx):
        r = requests.get(f"{API}/payments/payouts", headers=_h(ctx["retailer"]["token"]))
        assert r.status_code == 403

    def test_frozen_supplier_rejects_order(self, ctx):
        # snacknation is seeded frozen; placing order with it (any method) should 403.
        # If a previous integration run settled snack's invoice, re-freeze it for this check.
        fin = requests.get(f"{API}/admin/financials", headers=_h(ctx["admin"]["token"])).json()
        snack = next((s for s in fin["suppliers"] if "snack" in s["supplier_name"].lower()), None)
        if not snack or not snack.get("frozen"):
            # Force-freeze via mongo for test determinism
            try:
                import motor.motor_asyncio, asyncio, os as _os
                async def _freeze():
                    cli = motor.motor_asyncio.AsyncIOMotorClient(_os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
                    await cli[_os.environ.get("DB_NAME", "test_database")].users.update_one(
                        {"email": "snacknation@distro.com"}, {"$set": {"billing_frozen": True}})
                    cli.close()
                asyncio.run(_freeze())
            except Exception as e:
                pytest.skip(f"Cannot force-freeze snack: {e}")
        prods = requests.get(f"{API}/products").json()
        snack_prod = next((p for p in prods if "snack" in (p.get("supplier_name") or "").lower() and p["stock"] > p["moq"]), None)
        if not snack_prod:
            pytest.skip("No snacknation product available")
        r = _place_order(ctx["retailer"]["token"], snack_prod, payment_method="cash")
        assert r.status_code == 403, r.text
        # Also cash path
        r2 = _place_order(ctx["retailer"]["token"], snack_prod, payment_method="cash")
        assert r2.status_code == 403


# ---------- Paid-at-checkout orders accrue commission after delivery ----------

class TestCommissionAccrualAcrossPaymentMethods:
    @pytest.mark.parametrize("payment_method", ["cash", "bank_transfer"])
    def test_order_is_invoiced_after_delivery_without_checkout_withholding(self, ctx, payment_method):
        prod = _get_metro_product()
        before = requests.get(f"{API}/admin/financials", headers=_h(ctx["admin"]["token"]))
        assert before.status_code == 200
        before_data = before.json()["suppliers"]
        metro_before = next((s for s in before_data if "metro" in s["supplier_name"].lower()), None)
        assert metro_before is not None
        acc_before = metro_before["accrued_commission"]
        chk_before = metro_before.get("checkout_collected", 0)

        r = _place_order(ctx["retailer"]["token"], prod, payment_method=payment_method)
        assert r.status_code == 200
        order = r.json()["orders"][0]
        assert "supplier_payout" not in order
        supplier = next(value for value in (ctx["metro"], ctx["snack"])
                        if value["user"]["id"] == order["supplier_id"])
        if payment_method == "bank_transfer":
            confirmed = requests.post(f"{API}/supplier/orders/{order['id']}/confirm-bank-transfer",
                                     headers=_h(supplier["token"]))
            assert confirmed.status_code == 200, confirmed.text
        for status in ("Processing", "In Transit", "Delivered"):
            changed = requests.put(f"{API}/orders/{order['id']}/status", headers=_h(supplier["token"]),
                                   json={"status": status})
            assert changed.status_code == 200, changed.text

        after = requests.get(f"{API}/admin/financials", headers=_h(ctx["admin"]["token"]))
        metro_after = next(s for s in after.json()["suppliers"] if "metro" in s["supplier_name"].lower())
        active_rate = requests.get(f"{API}/admin/settings", headers=_h(ctx["admin"]["token"])).json()["fee_value"]
        expected_fee = round(order["total"] * active_rate / 100, 2)
        assert metro_after["accrued_commission"] >= acc_before + expected_fee - 0.01
        assert metro_after.get("checkout_collected", 0) <= chk_before + 0.01


# ---------- Authorization ----------

class TestAuthorization:
    def test_auto_debit_endpoints_are_removed(self):
        assert requests.post(f"{API}/cron/auto-debit").status_code == 404
