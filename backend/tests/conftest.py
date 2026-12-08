import os

import pytest

# server.py refuses to import without an explicit APP_ENV.
os.environ.setdefault("APP_ENV", "test")


def pytest_configure(config):
    if os.environ.get("RUN_LIVE_API_TESTS") == "1" and not os.environ.get("REACT_APP_BACKEND_URL", "").strip():
        raise pytest.UsageError("RUN_LIVE_API_TESTS requires an explicit REACT_APP_BACKEND_URL for an isolated test service")


@pytest.fixture(autouse=True)
def _no_real_image_uploads(monkeypatch):
    # backend/.env is loaded on import; tests must never upload to a real Cloudinary account.
    for name in ("CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"):
        monkeypatch.delenv(name, raising=False)
