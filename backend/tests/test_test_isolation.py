import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import validate_temporary_database, validate_test_environment


@pytest.fixture
def safe_environment():
    return {
        "APP_ENV": "test",
        "MONGO_URL": "mongodb://127.0.0.1:27843/?directConnection=true&replicaSet=test",
        "DB_NAME": "distro_test_" + "a" * 32,
        "TEST_AUDIT_DISABLED": "1",
    }


@pytest.mark.parametrize("changes", [
    {"MONGO_URL": ""},
    {"MONGO_URL": "mongodb+srv://example.com/"},
    {"MONGO_URL": "mongodb://127.0.0.1:27843,example.com:27017/?directConnection=true"},
    {"MONGO_URL": "mongodb://user:password@127.0.0.1:27843/?directConnection=true"},
    {"MONGO_URL": "mongodb://127.0.0.1:27843/?replicaSet=test"},
    {"MONGO_URL": "mongodb://127.0.0.1:27843/?directConnection=true&directconnection=false"},
    {"DB_NAME": "test_database"},
    {"MONGO_AUDIT_URL": "mongodb://example.com:27017/?directConnection=true"},
    {"ADMIN_REAL_MONGO_TESTS": "1", "ADMIN_TEST_MONGO_URL": "mongodb://example.com:27017/"},
    {"RUN_LIVE_API_TESTS": "1", "ISOLATED_LIVE_API_CONFIRMED": "1",
     "REACT_APP_BACKEND_URL": "https://example.com:443"},
])
def test_unsafe_database_or_service_configuration_is_rejected(safe_environment, changes):
    with pytest.raises(ValueError):
        validate_test_environment({**safe_environment, **changes})


def test_valid_isolated_configuration_is_accepted(safe_environment):
    validate_test_environment(safe_environment)


def test_cleanup_rejects_non_temporary_database_name():
    with pytest.raises(ValueError):
        validate_temporary_database("test_database", "distro_test_")


def test_pytest_rejects_remote_database_before_collection(safe_environment):
    environment = {**os.environ, **safe_environment, "MONGO_URL": "mongodb+srv://example.com/",
                   "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-o", "addopts=", "-o", "required_plugins=",
         "tests/test_admin_endpoint_security.py", "-q"],
        cwd=Path(__file__).resolve().parents[1], env=environment,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode != 0
    assert "MONGO_URL" in result.stderr
