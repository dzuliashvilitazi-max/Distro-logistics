import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mongomock_motor import AsyncMongoMockClient
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server

PLATFORM = {"fee_type": "percent", "fee_value": 3.0, "fee_payer": "supplier"}


@pytest.fixture
def settings_transaction(monkeypatch):
    @asynccontextmanager
    async def transaction():
        yield None

    monkeypatch.setattr(server, "activity_transaction", transaction)


def test_platform_default_without_custom_commission():
    resolved = server.resolve_commission(PLATFORM, {"id": "s"}, {"id": "d"})
    assert resolved["fee_source"] == "platform"
    assert server.compute_fee(200, resolved) == 6.0


def test_legacy_split_toggle_is_not_returned_to_clients():
    settings = server.public_settings({"payment_split_enabled": True, "fee_value": 3.0}, include_sensitive=True)
    assert "payment_split_enabled" not in settings


def test_store_commission_override_is_ignored_and_distributor_pays_fixed_rate():
    store = {"customCommissionType": "fixed", "customCommissionValue": 3, "commissionPayer": "retailer"}
    supplier = {"customCommissionType": "percent", "customCommissionValue": 1}
    resolved = server.resolve_commission(PLATFORM, store, supplier)
    assert (resolved["fee_source"], resolved["fee_payer"]) == ("platform", "supplier")
    assert server.compute_fee(200, resolved) == 6.0


def test_supplier_custom_commission_override_is_ignored():
    supplier = {"customCommissionType": "percent", "customCommissionValue": 2.5}
    resolved = server.resolve_commission(PLATFORM, {}, supplier)
    assert resolved["fee_source"] == "platform"
    assert resolved["fee_payer"] == "supplier"
    assert server.compute_fee(200, resolved) == 6.0


def test_explicit_supplier_rate_overrides_platform_for_new_order():
    supplier = {"platform_commission_rate": 2.5}
    resolved = server.resolve_commission(PLATFORM, {}, supplier)
    assert resolved["fee_source"] == "supplier"
    assert resolved["fee_payer"] == "supplier"
    assert server.compute_fee(200, resolved) == 5.0
    assert server.resolve_commission(PLATFORM, {}, {"platform_commission_rate": 0})["fee_value"] == 0


def test_active_admin_rate_drives_new_order_commission():
    settings = {"fee_type": "percent", "fee_value": 7.5, "fee_payer": "supplier"}
    resolved = server.resolve_commission(settings, {"id": "store"}, {"id": "supplier"})

    assert resolved["fee_value"] == 7.5
    assert resolved["fee_payer"] == "supplier"
    assert server.compute_fee(200, resolved) == 15.0


def test_legacy_fixed_platform_setting_falls_back_to_default_rate(monkeypatch):
    database = AsyncMongoMockClient()["legacy_platform_commission_test"]
    asyncio.run(database.settings.insert_one({
        "id": "platform", "fee_type": "fixed", "fee_value": 5.0, "fee_payer": "retailer",
    }))
    monkeypatch.setattr(server, "db", database)

    settings = asyncio.run(server.get_settings())

    assert settings["fee_type"] == "percent"
    assert settings["fee_value"] == 3.0
    assert settings["fee_payer"] == "supplier"


@pytest.mark.parametrize(("stored_rate", "expected_rate", "expected_source"), [
    (3.0, 3.0, "default"), (6.5, 6.5, "admin"),
])
def test_legacy_percent_setting_preserves_admin_rate_provenance(monkeypatch, stored_rate, expected_rate, expected_source):
    database = AsyncMongoMockClient()[f"legacy_percent_rate_{stored_rate}"]
    asyncio.run(database.settings.insert_one({
        "id": "platform", "fee_type": "percent", "fee_value": stored_rate, "fee_payer": "retailer",
    }))
    monkeypatch.setattr(server, "db", database)

    settings = asyncio.run(server.get_settings())

    assert settings["fee_value"] == expected_rate
    assert settings["fee_rate_source"] == expected_source


def test_admin_rate_change_is_audited_and_issuer_save_preserves_rate(monkeypatch, settings_transaction):
    database = AsyncMongoMockClient()["admin_commission_rate_test"]
    monkeypatch.setattr(server, "db", database)
    admin = {"id": "admin-1", "name": "Admin"}
    asyncio.run(server.get_settings())

    asyncio.run(server.write_settings(server.SettingsIn(fee_value=7.5), admin))
    after_rate_change = asyncio.run(server.get_settings())
    assert after_rate_change["fee_value"] == 7.5
    assert after_rate_change["fee_rate_source"] == "admin"
    assert after_rate_change["fee_history"][-1]["previous_rate"] == 3.0
    assert after_rate_change["fee_history"][-1]["rate"] == 7.5
    assert after_rate_change["fee_history"][-1]["changed_by"] == "admin-1"

    asyncio.run(server.write_settings(server.SettingsIn(issuer_name="Updated issuer"), admin))
    after_issuer_change = asyncio.run(server.get_settings())
    assert after_issuer_change["fee_value"] == 7.5
    assert len(after_issuer_change["fee_history"]) == 1


def test_issuer_must_be_confirmed_and_is_not_overwritten(monkeypatch, settings_transaction):
    database = AsyncMongoMockClient()["issuer_configuration_test"]
    monkeypatch.setattr(server, "db", database)
    admin = {"id": "admin", "name": "Admin"}
    asyncio.run(database.settings.insert_one({
        "id": "platform", "fee_type": "percent", "fee_value": 3,
        "issuer_name": "Existing company", "issuer_tax_id": "existing-tax-id",
        "issuer_iban": "GE01ZZ0000000000000000",
    }))
    with pytest.raises(server.HTTPException) as error:
        asyncio.run(server.do_generate_invoices())
    assert error.value.status_code == 409
    assert asyncio.run(database.invoices.count_documents({})) == 0
    settings = asyncio.run(server.get_settings())
    assert settings["issuer_name"] == "Existing company"
    asyncio.run(server.write_settings(server.SettingsIn(
        issuer_name="Confirmed company", issuer_tax_id="confirmed-tax-id",
        issuer_iban="GE01ZZ0000000000000000",
    ), admin))
    assert asyncio.run(server.get_settings())["issuer_confirmed"] is True
    assert asyncio.run(server.do_generate_invoices()) == []
    asyncio.run(server.write_settings(server.SettingsIn(issuer_name="Changed company"), admin))
    assert asyncio.run(server.get_settings())["issuer_confirmed"] is False


def test_invalid_issuer_iban_cannot_confirm(monkeypatch):
    database = AsyncMongoMockClient()["invalid_issuer_configuration_test"]
    monkeypatch.setattr(server, "db", database)
    with pytest.raises(server.HTTPException) as error:
        asyncio.run(server.write_settings(server.SettingsIn(
            issuer_name="Company", issuer_tax_id="test-tax-id", issuer_iban="invalid",
        ), {"id": "admin"}))
    assert error.value.status_code == 422
    assert asyncio.run(database.settings.find_one({"id": "platform"})) is None
