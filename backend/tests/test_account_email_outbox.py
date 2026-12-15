import asyncio
from datetime import datetime, timedelta, timezone

from mongomock_motor import AsyncMongoMockClient

import account_email_outbox as outbox


def test_retry_succeeds_once_with_stable_idempotency_key():
    async def run():
        db = AsyncMongoMockClient()["email_retry"]
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        job = outbox.make_job("event", "user", "user@example.com", "Status changed", now)
        await db.account_email_outbox.insert_one(job)
        calls = []

        async def send(**kwargs):
            calls.append(kwargs)
            return (len(calls) > 1, "temporary error")

        assert await outbox.deliver_one(db, send, now)
        saved = await db.account_email_outbox.find_one({"id": job["id"]})
        assert saved["status"] == "pending" and saved["attempts"] == 1
        assert not await outbox.deliver_one(db, send, now + timedelta(seconds=59))
        assert await outbox.deliver_one(db, send, now + timedelta(seconds=60))
        saved = await db.account_email_outbox.find_one({"id": job["id"]})
        assert saved["status"] == "sent" and saved["attempts"] == 2
        assert [call["idempotency_key"] for call in calls] == [job["id"], job["id"]]
        assert not await outbox.deliver_one(db, send, now + timedelta(hours=2))

    asyncio.run(run())


def test_failures_are_bounded_and_expired_jobs_are_not_sent():
    async def run():
        db = AsyncMongoMockClient()["email_failure"]
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        job = outbox.make_job("event", "user", "user@example.com", "Status changed", now)
        await db.account_email_outbox.insert_one(job)
        attempts = []

        async def fail(**kwargs):
            attempts.append(kwargs)
            return False, "temporary"

        for seconds in (0, 60, 360, 1260, 4860):
            assert await outbox.deliver_one(db, fail, now + timedelta(seconds=seconds))
        saved = await db.account_email_outbox.find_one({"id": job["id"]})
        assert saved["status"] == "failed" and saved["attempts"] == 5
        assert len(attempts) == 5
        expired = outbox.make_job("old", "user", "user@example.com", "Old status", now)
        await db.account_email_outbox.insert_one(expired)
        assert not await outbox.deliver_one(db, fail, now + timedelta(hours=24))
        assert (await db.account_email_outbox.find_one({"id": expired["id"]}))["status"] == "failed"
        assert len(attempts) == 5

    asyncio.run(run())


def test_active_lease_prevents_concurrent_delivery():
    async def run():
        db = AsyncMongoMockClient()["email_lease"]
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        await db.account_email_outbox.insert_one(outbox.make_job("event", "user", "u@example.com", "Status", now))
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = []

        async def send(**kwargs):
            calls.append(kwargs)
            started.set()
            await finish.wait()
            return True, ""

        first = asyncio.create_task(outbox.deliver_one(db, send, now))
        await started.wait()
        assert not await outbox.deliver_one(db, send, now)
        finish.set()
        assert await first
        assert len(calls) == 1

    asyncio.run(run())
