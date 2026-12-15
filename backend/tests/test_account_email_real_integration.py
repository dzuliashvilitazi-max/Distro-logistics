import asyncio
import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import resend
from motor.motor_asyncio import AsyncIOMotorClient

import account_email_outbox
import email_service
from conftest import validate_temporary_database


@pytest.mark.skipif(
    os.environ.get("ADMIN_REAL_MONGO_TESTS") != "1",
    reason="Requires an isolated local MongoDB replica set.",
)
def test_outbox_retries_through_local_resend_compatible_server(monkeypatch):
    received = []

    class MailSink(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append({
                "path": self.path, "key": self.headers.get("Idempotency-Key"), "to": body.get("to"),
            })
            status = 503 if len(received) == 1 else 200
            payload = ({"name": "internal_server_error", "message": "temporary", "statusCode": 503}
                       if status == 503 else {"id": "local-message"})
            encoded = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    sink = ThreadingHTTPServer(("127.0.0.1", 0), MailSink)
    thread = threading.Thread(target=sink.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(resend, "api_url", f"http://127.0.0.1:{sink.server_port}")
    monkeypatch.setattr(email_service, "EMAIL_REPLY_TO", None)
    monkeypatch.setenv("RESEND_API_KEY", "local-test-key")
    monkeypatch.setenv("EMAIL_FROM", "Test <test@example.com>")

    async def run():
        client = AsyncIOMotorClient(os.environ["ADMIN_TEST_MONGO_URL"], serverSelectionTimeoutMS=5000)
        name = f"mail_outbox_test_{uuid.uuid4().hex}"
        validate_temporary_database(name, "mail_outbox_test_")
        db = client[name]
        now = datetime.now(timezone.utc)
        job = account_email_outbox.make_job("event", "user", "recipient@example.com", "Account updated", now)
        try:
            await db.account_email_outbox.insert_one(job)
            assert await account_email_outbox.deliver_one(db, email_service.try_send_email_detailed, now)
            saved = await db.account_email_outbox.find_one({"id": job["id"]})
            assert saved["status"] == "pending" and saved["attempts"] == 1
            assert await account_email_outbox.deliver_one(
                db, email_service.try_send_email_detailed, now + timedelta(seconds=60),
            )
            saved = await db.account_email_outbox.find_one({"id": job["id"]})
            assert saved["status"] == "sent" and saved["attempts"] == 2
            assert received == [
                {"path": "/emails", "key": job["id"], "to": ["recipient@example.com"]},
                {"path": "/emails", "key": job["id"], "to": ["recipient@example.com"]},
            ]
        finally:
            await client.drop_database(name)
            client.close()

    try:
        asyncio.run(run())
    finally:
        sink.shutdown()
        sink.server_close()
        thread.join(timeout=5)
