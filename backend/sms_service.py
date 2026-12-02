"""Best-effort SMS delivery for transactional store status notifications."""
import logging
import os

import httpx

logger = logging.getLogger("distro.sms")


async def send_sms(phone_number: str, message: str) -> dict:
    account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    from_number = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
    if not all((account_sid, auth_token, from_number)):
        logger.warning("SMS skipped: Twilio credentials are not configured.")
        return {"status": "not_configured"}
    if not phone_number or not phone_number.strip():
        logger.warning("SMS skipped: recipient phone number is missing.")
        return {"status": "missing_phone"}

    endpoint = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.post(
                endpoint,
                data={"To": phone_number.strip(), "From": from_number, "Body": message},
                auth=(account_sid, auth_token),
            )
        if response.is_success:
            return {"status": "sent"}
        logger.warning("SMS provider rejected a notification (HTTP %s).", response.status_code)
        return {"status": "failed", "error": "provider_rejected"}
    except httpx.HTTPError:
        logger.warning("SMS provider request failed.")
        return {"status": "failed", "error": "provider_unavailable"}