"""Durable delivery for account-status emails."""
import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from html import escape

from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

logger = logging.getLogger("distro.account_email")
MAX_ATTEMPTS = 5
RETRY_DELAYS = (60, 300, 900, 3600)
LEASE_SECONDS = 120


def timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def make_job(event_id: str, user_id: str, email: str, message: str, created_at: datetime) -> dict:
    return {
        "id": f"account-status-{event_id}", "user_id": user_id, "email": email, "message": message,
        "status": "pending", "attempts": 0, "created_at": timestamp(created_at),
        "next_attempt_at": timestamp(created_at), "deadline": timestamp(created_at + timedelta(hours=23)),
    }


async def deliver_one(database, send, now=None) -> bool:
    provided_now = now
    now = now or datetime.now(timezone.utc)
    current = timestamp(now)
    available = {"$or": [{"lease_until": {"$exists": False}}, {"lease_until": {"$lte": current}}]}
    await database.account_email_outbox.update_many(
        {"status": "pending", **available, "$and": [{"$or": [
            {"attempts": {"$gte": MAX_ATTEMPTS}}, {"deadline": {"$lte": current}},
        ]}]},
        {"$set": {"status": "failed", "failed_at": current, "failure": "retry_limit_or_deadline"}},
    )
    lease = str(uuid.uuid4())
    job = await database.account_email_outbox.find_one_and_update(
        {"status": "pending", "attempts": {"$lt": MAX_ATTEMPTS}, "deadline": {"$gt": current},
         "next_attempt_at": {"$lte": current}, **available},
        {"$set": {"lease_token": lease, "lease_until": timestamp(now + timedelta(seconds=LEASE_SECONDS))},
         "$inc": {"attempts": 1}},
        sort=[("next_attempt_at", 1)], return_document=ReturnDocument.AFTER,
    )
    if not job:
        return False
    try:
        sent, _ = await asyncio.wait_for(send(
            to=job["email"], subject="Distro Logistics: ანგარიშის სტატუსი",
            html=f"<p>{escape(job['message'])}</p>", idempotency_key=job["id"],
        ), timeout=60)
    except asyncio.TimeoutError:
        logger.warning("Account status email timed out for event %s", job["id"])
        sent = False
    completed = datetime.now(timezone.utc) if provided_now is None else provided_now
    changes = {"last_attempt_at": timestamp(completed)}
    if sent:
        changes.update({"status": "sent", "sent_at": timestamp(completed)})
    elif job["attempts"] >= MAX_ATTEMPTS:
        changes.update({"status": "failed", "failed_at": timestamp(completed), "failure": "retry_limit"})
        logger.error("Account status email permanently failed for event %s", job["id"])
    else:
        changes["next_attempt_at"] = timestamp(completed + timedelta(seconds=RETRY_DELAYS[job["attempts"] - 1]))
        logger.warning("Account status email failed; retry scheduled for event %s", job["id"])
    result = await database.account_email_outbox.update_one(
        {"id": job["id"], "status": "pending", "lease_token": lease},
        {"$set": changes, "$unset": {"lease_token": "", "lease_until": ""}},
    )
    if result.matched_count != 1:
        logger.error("Account status email lease was lost for event %s", job["id"])
    return True


async def run(database, send):
    while True:
        try:
            processed = await deliver_one(database, send)
            if not processed:
                await asyncio.sleep(10)
        except PyMongoError:
            logger.exception("Account email outbox database error")
            await asyncio.sleep(10)
