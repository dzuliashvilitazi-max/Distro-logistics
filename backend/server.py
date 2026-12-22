from dotenv import load_dotenv
from pathlib import Path
load_dotenv(Path(__file__).parent / '.env')

import os
import re
import base64
import ipaddress
import uuid
import json
import jwt
import bcrypt
import logging
import math
import asyncio
import copy
import time
import traceback
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone, timedelta
from html import escape as html_escape
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_HALF_UP
from bson.decimal128 import Decimal128
from bson import BSON
from urllib.parse import urlsplit
import money as moneylib
from product_media import complete_product_media
import product_images
import login_throttle
import account_email_outbox
import distributor_reports as reports

from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request, Form, Response, WebSocket, WebSocketDisconnect
from starlette.middleware.gzip import GZipMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import DeleteOne, ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError, PyMongoError
from pydantic import BaseModel, Field, EmailStr, ValidationError, field_validator, model_validator

from seed import ensure_admin_account, purge_demo_accounts
from delivery_routes import sequence_stops

import io
import inspect
import pandas as pd
from fastapi import File, UploadFile, Query
import secrets
import hmac
import hashlib
import random
import httpx
from fastapi import Header, BackgroundTasks
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse
from email_service import try_send_email, try_send_email_detailed, invoice_email_html, reminder_email_html, otp_email_html, password_reset_otp_email_html
from invoices import build_invoice_pdf
from invoices import build_order_invoice_pdf
from logos import LogoError, process_upload, save_logo, delete_logo, logo_bytes
from migrations import migrate_product_media, migrate_store_branches, migrate_store_finance, migrate_supplier_warehouses
from waybills import build_waybill_html
import web_push
import sms_service
import sms_service
from tbc_gateway import TBCGatewayError, credentials_override as tbc_credentials, create_payment as create_tbc_payment, get_payment as get_tbc_payment, validate_configuration as validate_tbc_configuration
from bog_gateway import BOGGatewayError, credentials_override as bog_credentials, callback_url as bog_callback_url, create_order as create_bog_order, get_order as get_bog_order, validate_configuration as validate_bog_configuration, verify_callback_signature

import security as safeguards
from inventory_sync import InventorySyncAdapter

# Fail closed: refuse to start without an explicit APP_ENV and, in production, the required secrets.
safeguards.validate_production_environment(os.environ)

mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url, **safeguards.mongo_client_options(mongo_url, os.environ))
db = client[os.environ['DB_NAME']]
audit_url = os.environ.get("MONGO_AUDIT_URL", "").strip()
audit_client = (AsyncIOMotorClient(audit_url, **safeguards.mongo_client_options(audit_url, os.environ))
                if audit_url else None)
audit_db = audit_client[os.environ.get("AUDIT_DB_NAME", "distro_audit")] if audit_client is not None else None


def _audit_collection(name: str):
    target = audit_db if audit_db is not None else db
    try:
        return target[name]
    except TypeError:
        return getattr(target, name)


# In production, the audit URI uses a dedicated find+insert-only MongoDB role.
financial_audit_logs = safeguards.AppendOnlyCollection(lambda: _audit_collection("financial_audit_logs"))
connection_audit_logs = safeguards.AppendOnlyCollection(lambda: _audit_collection("connection_audit_logs"))

JWT_SECRET = os.environ['JWT_SECRET']
JWT_ALGORITHM = "HS256"

# FastAPI native telemetry is optional. Disable it to avoid an incompatible
# OpenTelemetry get_logger call signature crashing requests on auth and other routes.
_fastapi_init_params = inspect.signature(FastAPI.__init__).parameters
app = FastAPI(telemetry={
    "tracing": False,
    "metrics": False,
    "logs": False,
    "operation_spans": False,
}) if "telemetry" in _fastapi_init_params else FastAPI()
api = APIRouter()
security = HTTPBearer(auto_error=False)

logging.basicConfig(level=logging.INFO)
safeguards.install_log_redaction()
logger = logging.getLogger("distro")


class LocationSocketManager:
    def __init__(self):
        self.supplier_clients: Dict[str, Dict[WebSocket, Optional[str]]] = {}
        self.order_clients: Dict[str, set] = {}

    def connect_supplier(self, supplier_id: str, warehouse_id: Optional[str], websocket: WebSocket):
        self.supplier_clients.setdefault(supplier_id, {})[websocket] = warehouse_id

    def connect_order(self, order_id: str, websocket: WebSocket):
        self.order_clients.setdefault(order_id, set()).add(websocket)

    def disconnect_supplier(self, supplier_id: str, websocket: WebSocket):
        clients = self.supplier_clients.get(supplier_id, {})
        clients.pop(websocket, None)
        if not clients:
            self.supplier_clients.pop(supplier_id, None)

    def disconnect_order(self, order_id: str, websocket: WebSocket):
        clients = self.order_clients.get(order_id, set())
        clients.discard(websocket)
        if not clients:
            self.order_clients.pop(order_id, None)

    async def broadcast_supplier(self, supplier_id: str, warehouse_id: Optional[str], payload: dict):
        clients = self.supplier_clients.get(supplier_id, {})
        targets = [
            websocket for websocket, scoped_warehouse in clients.items()
            if scoped_warehouse is None or scoped_warehouse == warehouse_id
        ]
        await asyncio.gather(*(self._send(websocket, payload) for websocket in targets), return_exceptions=True)

    async def broadcast_order(self, order_id: str, payload: dict):
        targets = list(self.order_clients.get(order_id, set()))
        await asyncio.gather(*(self._send(websocket, payload) for websocket in targets), return_exceptions=True)

    @staticmethod
    async def _send(websocket: WebSocket, payload: dict):
        try:
            await websocket.send_json(payload)
        except Exception:
            return


location_sockets = LocationSocketManager()
DELIVERY_GEOFENCE_RADIUS_METERS = 25
DELIVERY_GEOFENCE_MAX_ACCURACY_METERS = 25


# ---------- helpers ----------
def hash_password(p: str) -> str:
    return bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()

def verify_password(p: str, h: str) -> bool:
    try:
        return bcrypt.checkpw(p.encode(), h.encode())
    except Exception:
        return False


_DUMMY_PASSWORD_HASH = hash_password("distro-timing-equalizer")

def create_token(user_id: str, user: Optional[dict] = None) -> str:
    payload = {"sub": user_id, "exp": datetime.now(timezone.utc) + timedelta(days=7), "type": "access"}
    if user:
        access_role = user.get("supplier_access_role")
        payload.update({
            "role": ("Branch Manager" if access_role == "branch_manager" else "Global Admin")
            if user.get("role") == "supplier" else user.get("role"),
            "app_role": user.get("role"),
            "assigned_branch_id": user.get("assigned_branch_id"),
            "store_access_role": user.get("store_access_role"),
        })
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@asynccontextmanager
async def activity_transaction():
    async with await client.start_session() as session:
        async with session.start_transaction():
            yield session


async def record_account_activity(target_id: str, action: str, actor_id: str,
                                  entity_id: Optional[str] = None, session=None) -> None:
    event = {
        "id": str(uuid.uuid4()), "target_user_id": target_id, "action": action,
        "actor_id": actor_id, "created_at": now_iso(),
    }
    if entity_id:
        event["entity_id"] = entity_id
    try:
        await db.account_activity.insert_one(event, **({"session": session} if session is not None else {}))
    except PyMongoError as error:
        if session is not None:
            raise
        logger.exception("Could not record account activity %s for %s", action, target_id)
        raise HTTPException(503, "The action may have succeeded, but its activity record failed; contact support.") from error


def suspended_supplier_owner(user: dict) -> bool:
    return (
        user.get("role") == "supplier"
        and user.get("status") == "suspended"
        and user.get("supplier_id") in (None, "", user.get("id"))
    )


async def ensure_account_access(user: dict) -> None:
    if user.get("role") not in ("admin", "supplier", "retailer"):
        return
    if not suspended_supplier_owner(user) and (
        user.get("status", "active") != "active" or user.get("active") is False
    ):
        raise HTTPException(403, "Your account is not active. Administrative approval or activation is required.")
    if user.get("role") not in ("supplier", "retailer"):
        return
    owner_id = user.get("supplier_id") if user["role"] == "supplier" else user.get("retailer_id")
    if owner_id and owner_id != user.get("id"):
        owner = await db.users.find_one(
            {"id": owner_id, "role": user["role"]}, {"_id": 0, "id": 1, "status": 1, "active": 1}
        )
        if owner is None or (
            not suspended_supplier_owner({**owner, "role": user["role"]})
            and (owner.get("status", "active") != "active" or owner.get("active") is False)
        ):
            raise HTTPException(403, "The business account is not active.")


def _analytics_date_range(start_date: Optional[str], end_date: Optional[str], max_days: int = 366):
    if not start_date and not end_date:
        return None
    first = last = None
    try:
        first = date.fromisoformat(start_date) if start_date else None
        last = date.fromisoformat(end_date) if end_date else None
    except (TypeError, ValueError):
        raise HTTPException(400, "Dates must use YYYY-MM-DD format.")
    if (first and first.isoformat() != start_date) or (last and last.isoformat() != end_date):
        raise HTTPException(400, "Dates must use YYYY-MM-DD format.")
    if first and last and first > last:
        raise HTTPException(400, "start_date must be on or before end_date.")
    if first and last and (last - first).days + 1 > max_days:
        raise HTTPException(422, f"Date range cannot exceed {max_days} days.")
    return first, last


def _analytics_date_query(field: str, date_range) -> dict:
    if not date_range:
        return {}
    first, last = date_range
    bounds = {}
    if first:
        bounds["$gte"] = moneylib.platform_day_start_utc(first).isoformat()
    if last:
        bounds["$lt"] = moneylib.platform_day_start_utc(last + timedelta(days=1)).isoformat()
    return {field: bounds}

async def get_current_user(request: Request, cred: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> dict:
    token = cred.credentials if cred else request.cookies.get("access_token")
    if not token:
        raise HTTPException(401, "Not authenticated")
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid token")
    user = await db.users.find_one({"id": payload["sub"]}, {"_id": 0, "password_hash": 0})
    if not user:
        raise HTTPException(401, "User not found")
    await ensure_account_access(user)
    user = safeguards.transform_iban_fields(user, encrypt=False)
    if user.get("role") == "retailer" and user.get("active") is False:
        raise HTTPException(403, "Store staff account is inactive.")
    if user.get("role") == "supplier":
        if user.get("active") is False and not suspended_supplier_owner(user):
            raise HTTPException(403, "Distributor staff account is inactive.")
        user.setdefault("supplier_access_role", "branch_manager" if user.get("supplier_id") else "global_admin")
        if user["supplier_access_role"] == "branch_manager" and not user.get("assigned_branch_id"):
            raise HTTPException(403, "A branch manager must be assigned to a warehouse.")
        user["branch_role"] = "Branch Manager" if user["supplier_access_role"] == "branch_manager" else "Global Admin"
    elif user.get("role") == "retailer":
        user.setdefault("store_access_role", "global_admin")
        user["branch_role"] = {
            "global_admin": "Global Admin",
            "branch_manager": "Branch Manager",
            "staff": "Staff",
        }.get(user["store_access_role"], "Staff")
        user["permissions"] = effective_store_permissions(user)
    return user


async def authenticate_websocket(websocket: WebSocket) -> Optional[dict]:
    try:
        credentials = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        token = credentials.get("token") if isinstance(credentials, dict) else None
        if not token:
            raise ValueError("Missing access token")
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user = await db.users.find_one({"id": payload.get("sub")}, {"_id": 0, "password_hash": 0})
        if not user:
            raise ValueError("User not found")
        try:
            await ensure_account_access(user)
        except HTTPException as error:
            raise ValueError("Account is not active") from error
        if user.get("role") == "supplier":
            user.setdefault("supplier_access_role", "branch_manager" if user.get("supplier_id") else "global_admin")
        elif user.get("role") == "retailer":
            user.setdefault("store_access_role", "global_admin")
        return user
    except (asyncio.TimeoutError, ValueError, jwt.InvalidTokenError, KeyError):
        await websocket.close(code=1008, reason="Authentication required")
        return None

def require_role(*roles):
    async def checker(user: dict = Depends(get_current_user)) -> dict:
        if user["role"] not in roles:
            raise HTTPException(403, "Insufficient permissions")
        return user
    return checker


def supplier_owner_id(user: dict) -> str:
    return user.get("supplier_id") or user["id"]


def store_owner_id(user: dict) -> str:
    return user.get("retailer_id") or user["id"]


def require_store_owner(user: dict) -> None:
    if user.get("store_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the store owner can manage store settings.")


STORE_PERMISSION_FLAGS = (
    "canViewFinancials", "canManageInventory", "canChangePrices", "canAccessPOS", "canManageApi",
    "canManageOrders",
)

def default_store_permissions(role: str) -> dict:
    return {
        flag: flag in ("canManageInventory", "canAccessPOS", "canManageOrders")
        for flag in STORE_PERMISSION_FLAGS
    }


def effective_store_permissions(user: dict) -> dict:
    """Owners hold every flag; staff only the flags explicitly granted to them."""
    role = user.get("store_access_role", "global_admin")
    if role == "global_admin":
        return {flag: True for flag in STORE_PERMISSION_FLAGS}
    stored = user.get("permissions")
    if not isinstance(stored, dict):
        stored = default_store_permissions(role)
    return {flag: stored.get(flag) is True for flag in STORE_PERMISSION_FLAGS}


def require_store_permission(flag: str):
    """Dependency factory: store owner always passes, staff need the flag enabled."""
    if flag not in STORE_PERMISSION_FLAGS:
        raise ValueError(f"Unknown permission flag: {flag}")

    async def dependency(user: dict = Depends(require_role("retailer"))) -> dict:
        if not effective_store_permissions(user)[flag]:
            raise HTTPException(403, f"Permission required: {flag}")
        return user

    return dependency


def validate_store_permissions(value: Optional[dict]) -> Optional[dict]:
    if value is None:
        return None
    unknown = set(value) - set(STORE_PERMISSION_FLAGS)
    if unknown:
        raise ValueError(f"Unknown permissions: {', '.join(sorted(unknown))}")
    if not all(isinstance(flag, bool) for flag in value.values()):
        raise ValueError("Permission flags must be true or false.")
    return {flag: bool(value.get(flag, False)) for flag in STORE_PERMISSION_FLAGS}


def require_supplier_permission(user: dict, permission: str) -> None:
    if user.get("role") != "supplier":
        raise HTTPException(403, "Not allowed.")
    if user.get("supplier_access_role") == "branch_manager":
        permissions = set(user.get("operational_permissions", []))
        aliases = {
            "routes": {"routes", "deliveries"},
            "drivers": {"drivers", "deliveries"},
            "inventory": {"inventory"},
            "orders": {"orders"},
            "finance": {"finance"},
            "transfers": {"transfers"},
        }
        if not permissions.intersection(aliases.get(permission, {permission})):
            raise HTTPException(403, "You do not have permission to perform this operation.")


async def supplier_warehouse_id(user: dict, requested_id: Optional[str] = None) -> Optional[str]:
    owner_id = supplier_owner_id(user)
    assigned_id = user.get("assigned_branch_id") if user.get("supplier_access_role") == "branch_manager" else None
    if user.get("supplier_access_role") == "branch_manager" and not assigned_id:
        raise HTTPException(403, "A branch manager must be assigned to a warehouse.")
    if assigned_id:
        if requested_id not in (None, "", assigned_id):
            raise HTTPException(403, "Branch managers cannot access another warehouse.")
        requested_id = assigned_id
    if requested_id in (None, "", "all"):
        return None
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    if warehouse_collection is None:
        raise HTTPException(404, "Warehouse not found.")
    warehouse = await warehouse_collection.find_one(
        {"id": requested_id, "supplier_id": owner_id, "active": True}, {"_id": 0, "id": 1},
    )
    if not warehouse:
        raise HTTPException(404, "Warehouse not found.")
    return requested_id


def order_payment_totals(order: dict) -> tuple[float, float]:
    total = moneylib.q(order.get("total"))
    if "amount_paid" in order:
        raw_paid = moneylib.amount_or_zero(order.get("amount_paid"))
    else:
        raw_paid = total if (
            not order.get("external_order")
            and (order.get("paid_at_checkout") or order.get("payment_status") == "Succeeded")
        ) else moneylib.ZERO
    amount_paid = min(total, max(moneylib.ZERO, raw_paid))
    return moneylib.as_json(total), moneylib.as_json(max(moneylib.ZERO, total - amount_paid))


def _encrypt_sensitive_fields(document: dict) -> dict:
    if not os.environ.get("FIELD_ENCRYPTION_KEY", "").strip():
        return document
    return safeguards.transform_iban_fields(document, encrypt=True)


def _decrypt_sensitive_fields(document: dict) -> dict:
    return safeguards.transform_iban_fields(document, encrypt=False)


async def log_financial_event(action: str, actor: dict, entity: str, entity_id: str,
                              before=None, after=None, status: Optional[str] = None,
                              session=None, audit_collection=None, **extra) -> None:
    """Append-only audit record; entries are never updated or deleted by the API."""
    action_lower = action.lower()
    event_status = status or (
        "error" if any(token in action_lower for token in ("blocked", "failed", "error"))
        else "pending" if "pending" in action_lower
        else "success"
    )
    event = {
        "id": str(uuid.uuid4()), "action": action, "entity": entity, "entity_id": entity_id,
        "actor_id": (actor or {}).get("id"),
        "actor_name": (actor or {}).get("business_name") or (actor or {}).get("name", ""),
        "before": before, "after": after, "at": now_iso(), "status": event_status, **extra,
    }
    target = audit_collection if audit_collection is not None else financial_audit_logs
    if session is None:
        await target.insert_one(event)
    else:
        await target.insert_one(event, session=session)


def bank_account_snapshot(supplier: Optional[dict]) -> dict:
    """Frozen copy of the supplier's bank details, stored on the order at creation time."""
    supplier = _decrypt_sensitive_fields(supplier or {})
    accounts = [dict(account) for account in supplier.get("bank_accounts") or []]
    return _encrypt_sensitive_fields({
        "bank_name": supplier.get("bank_name", ""), "iban": supplier.get("iban", ""),
        "bank_accounts": accounts, "captured_at": now_iso(),
    })


async def outstanding_debt(order_query: dict) -> tuple[float, int]:
    """Unpaid balance and count of open orders matching the query (cancelled/external/unconfirmed gateway excluded)."""
    orders = await db.orders.find(
        {**order_query, "external_order": {"$ne": True}, "status": {"$ne": "Cancelled"}}, {"_id": 0},
    ).to_list(100000)
    debt, count = moneylib.ZERO, 0
    for order in orders:
        if order.get("payment_method") in {"tbc", "bog"} and order.get("payment_status") != "Succeeded":
            continue
        balance = moneylib.q(order_payment_totals(order)[1])
        if balance > 0:
            debt += balance
            count += 1
    return moneylib.as_json(debt), count

PAYMENT_REFERENCE_RE = re.compile(r"\bREF-INV-\d{4,}\b", re.IGNORECASE)


async def _next_payment_reference() -> str:
    await db.counters.update_one(
        {"_id": "bank_transfer_reference"},
        {"$inc": {"seq": 1}},
        upsert=True,
    )
    row = await db.counters.find_one({"_id": "bank_transfer_reference"}, {"_id": 0, "seq": 1})
    seq = int((row or {}).get("seq", 0) or 0)
    return f"REF-INV-{seq:04d}"


LIFECYCLE_BY_STATUS = {
    "Pending Payment": "NEW",
    "Pending": "NEW", "Processing": "APPROVED", "In Transit": "IN_TRANSIT",
    "Delivered": "DELIVERED", "Cancelled": "CANCELLED",
}
STATUS_BY_LIFECYCLE = {
    "NEW": "Pending", "APPROVED": "Processing", "IN_TRANSIT": "In Transit",
    "DELIVERED": "Delivered", "CANCELLED": "Cancelled", "REJECTED": "Cancelled",
}


def lifecycle_status(order: dict) -> str:
    if order.get("status") == "Cancelled" and order.get("rejected"):
        return "REJECTED"
    return LIFECYCLE_BY_STATUS.get(order.get("status"), "NEW")


def order_payment_fields(order: dict) -> dict:
    total, balance = order_payment_totals(order)
    paid = moneylib.as_json(moneylib.q(total) - moneylib.q(balance))
    status = "PAID" if balance <= 0 and total > 0 else ("PARTIAL" if paid > 0 else "UNPAID")
    return {"paymentStatus": status, "paidAmount": paid, "totalAmount": total, "balance": balance}


async def sync_order_payment_fields(order_id: str) -> None:
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if order:
        await db.orders.update_one({"id": order_id}, {"$set": order_payment_fields(order)})


def order_delivery_date(order: dict) -> Optional[datetime]:
    delivered_at = order.get("delivered_at")
    if not delivered_at:
        delivered_at = next(
            (entry.get("at") for entry in reversed(order.get("timeline", []))
             if entry.get("status") == "Delivered" and entry.get("at")),
            None,
        )
    if not delivered_at and order.get("status") == "Delivered":
        delivered_at = order.get("updated_at")
    if not delivered_at:
        return None
    try:
        delivered = datetime.fromisoformat(str(delivered_at).replace("Z", "+00:00"))
    except ValueError:
        logger.warning("Invalid delivery timestamp on order %s", order.get("id"))
        return None
    if delivered.tzinfo is None:
        delivered = delivered.replace(tzinfo=timezone.utc)
    return delivered


def finance_order_view(order: dict, terms: Optional[dict], now: Optional[datetime] = None) -> dict:
    total, balance = order_payment_totals(order)
    amount_paid = moneylib.as_json(moneylib.q(total) - moneylib.q(balance))
    delivered_at = order_delivery_date(order)
    configured_due_days = terms.get("payment_due_days", 14) if terms else 14
    due_days = order.get("payment_due_days", configured_due_days)
    if due_days is not None:
        if isinstance(due_days, bool):
            raise ValueError("Stored payment deadline must be an integer or None.")
        due_days = int(due_days)
    due_at = delivered_at + timedelta(days=due_days) if delivered_at and due_days is not None else None
    now = now or datetime.now(timezone.utc)
    if balance <= 0:
        payment_status = "paid"
    elif due_at and due_at.astimezone(ZoneInfo("Asia/Tbilisi")).date() < now.astimezone(ZoneInfo("Asia/Tbilisi")).date():
        payment_status = "overdue"
    elif amount_paid > 0:
        payment_status = "partially_paid"
    else:
        payment_status = "unpaid"
    view = dict(order)
    view.update({
        "total": total,
        "amount_paid": amount_paid,
        "balance_due": balance,
        "payment_status": payment_status,
        "payment_due_days": due_days,
        "payment_due_date": due_at.isoformat() if due_at else None,
        "delivered_at": delivered_at.isoformat() if delivered_at else order.get("delivered_at"),
        "payment_entries": order.get("payment_entries", []),
    })
    return view


async def _consignment_outstanding_by_account(
    supplier_id: Optional[str] = None, retailer_id: Optional[str] = None, session=None,
) -> dict:
    query = {
        "external_order": {"$ne": True},
        "payment_method": "consignment", "status": {"$nin": ["Cancelled", "Rejected"]},
    }
    if supplier_id is not None:
        query["supplier_id"] = supplier_id
    if retailer_id is not None:
        query["retailer_id"] = retailer_id
    projection = {
        "_id": 0, "supplier_id": 1, "retailer_id": 1, "total": 1, "amount_paid": 1,
        "payment_status": 1, "paid_at_checkout": 1, "external_order": 1,
    }
    kwargs = {"session": session} if session is not None else {}
    outstanding = {}
    async for order in db.orders.find(query, projection, **kwargs):
        account = (order.get("supplier_id"), order.get("retailer_id"))
        outstanding[account] = outstanding.get(account, moneylib.ZERO) + moneylib.q(order_payment_totals(order)[1])
    return outstanding


async def _consignment_outstanding_for_store(supplier_id: str, retailer_id: str, session=None) -> Decimal:
    balances = await _consignment_outstanding_by_account(supplier_id, retailer_id, session=session)
    return balances.get((supplier_id, retailer_id), moneylib.ZERO)


async def resolve_store_branch(user: dict, branch_id: Optional[str]) -> str:
    owner_id = store_owner_id(user)
    assigned_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
    if assigned_id:
        if branch_id not in (None, "", assigned_id):
            raise HTTPException(403, "Store staff cannot access another branch.")
        branch_id = assigned_id
    resolved_id = branch_id or user.get("default_branch_id")
    if resolved_id:
        branch = await db.store_branches.find_one({
            "id": resolved_id, "retailer_id": owner_id, "active": True,
        }, {"id": 1})
        if not branch and resolved_id != owner_id:
            raise HTTPException(404, "Active store branch not found.")
        return resolved_id
    if assigned_id:
        raise HTTPException(403, "Store staff do not have an assigned branch.")
    return owner_id


# ---------- models ----------
class RegisterIn(BaseModel):
    email: EmailStr
    password: str
    name: str
    role: str  # retailer | supplier
    business_name: Optional[str] = ""
    address: Optional[str] = ""
    city: Optional[str] = ""
    cities: List[str] = Field(default_factory=list)
    identification_number: str  # Tax ID / Personal ID (mandatory)
    phone: Optional[str] = ""
    category: Optional[str] = ""  # legacy free-text category (kept for compatibility)
    category_ids: List[str] = Field(default_factory=list)  # supplier: selected Category ids (many-to-many)
    business_sectors: List[str] = Field(default_factory=list)  # supplier: served business sectors
    establishment_type: Optional[str] = ""  # retailer only
    establishment_type_other: Optional[str] = ""
    # bank name is optional; the account number is mandatory for every new account.
    bank_name: Optional[str] = ""
    iban: str
    accept_terms: bool = False
    accept_distributor_agreement: bool = False
    vat_registered: bool  # VAT payer (mandatory choice)

    @field_validator("cities")
    @classmethod
    def validate_cities_list(cls, v):
        return _validate_cities(v)

    @field_validator("city")
    @classmethod
    def validate_single_city(cls, v):
        return (_validate_cities(v, allow_all=False) or [""])[0] if v else ""

    @field_validator("phone", mode="before")
    @classmethod
    def validate_phone_number(cls, value):
        return normalize_georgian_phone(value) if value else ""

    @field_validator('identification_number')
    @classmethod
    def validate_tax_id(cls, v: str) -> str:
            if not v.isdigit() or len(v) not in [9, 11]:
                raise ValueError('საიდენტიფიკაციო ან პირადი ნომერი უნდა შედგებოდეს ზუსტად 9 ან 11 ციფრისგან!')
            return v

    @field_validator("iban")
    @classmethod
    def validate_registration_iban(cls, value: str) -> str:
        return _validate_iban(value)
class StaffFirstPasswordIn(BaseModel):
    email: EmailStr
    temporary_password: str = Field(min_length=8, max_length=100)
    new_password: str = Field(min_length=8, max_length=72)

    @field_validator("new_password")
    @classmethod
    def validate_new_password_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be 72 UTF-8 bytes or fewer.")
        return value


class SupplierWarehouseIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    city: str = Field(min_length=2, max_length=100)
    servedCities: Optional[List[str]] = None
    address: str = Field(default="", max_length=500)
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lng: Optional[float] = Field(default=None, ge=-180, le=180)
    active: bool = True
    is_default: bool = False

    @model_validator(mode="after")
    def validate_coordinate_pair(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both map coordinates are required.")
        return self

    @field_validator("servedCities", mode="before")
    @classmethod
    def validate_served_cities(cls, value):
        if value is None:
            return None
        cities = _validate_cities(value, allow_all=False)
        if not cities:
            raise ValueError("Select at least one city served by this warehouse.")
        return cities

    @field_validator("name", "city", "address")
    @classmethod
    def clean_warehouse_text(cls, value: str) -> str:
        return value.strip()


class WarehouseTransferIn(BaseModel):
    product_id: str
    from_warehouse_id: str
    to_warehouse_id: str
    quantity: int = Field(gt=0, le=100000)
    note: str = Field(default="", max_length=300)

    @field_validator("note")
    @classmethod
    def clean_transfer_note(cls, value: str) -> str:
        return value.strip()


class SupplierStaffIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    phone: str = Field(default="", max_length=40)
    branch_id: str
    operational_permissions: List[str] = Field(default_factory=lambda: ["orders", "inventory", "drivers", "routes"])
    permissions: Optional[dict[str, bool]] = None
    active: bool = True

    @field_validator("name", "phone")
    @classmethod
    def clean_staff_name(cls, value: str) -> str:
        return value.strip()

    @field_validator("operational_permissions")
    @classmethod
    def validate_staff_permissions(cls, value: List[str]) -> List[str]:
        allowed = {"orders", "inventory", "drivers", "routes", "finance", "transfers"}
        if not set(value).issubset(allowed):
            raise ValueError("Unsupported operational permission.")
        return list(dict.fromkeys(value))

    def resolved_permissions(self) -> List[str]:
        if self.permissions is None:
            return self.operational_permissions
        allowed = {"orders", "inventory", "transfers", "deliveries"}
        if not set(self.permissions).issubset(allowed):
            raise ValueError("Unsupported operational permission.")
        permissions = {key for key, enabled in self.permissions.items() if enabled}
        resolved = []
        if "orders" in permissions:
            resolved.append("orders")
        if "inventory" in permissions:
            resolved.append("inventory")
        if "transfers" in permissions:
            resolved.append("transfers")
        if "deliveries" in permissions:
            resolved.extend(["drivers", "routes"])
        return resolved


class StoreStaffIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    branch_id: str
    role: str
    permissions: Optional[Dict[str, Any]] = None

    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, value):
        return validate_store_permissions(value)

    @field_validator("name")
    @classmethod
    def clean_store_staff_name(cls, value: str) -> str:
        return value.strip()

    @field_validator("role")
    @classmethod
    def validate_store_staff_role(cls, value: str) -> str:
        if value not in {"branch_manager", "staff"}:
            raise ValueError("Role must be Branch Manager or Staff.")
        return value


class StoreStaffStatusIn(BaseModel):
    active: Optional[bool] = None
    role: Optional[str] = None
    branch_id: Optional[str] = None
    permissions: Optional[Dict[str, Any]] = None

    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, value):
        return validate_store_permissions(value)

    @field_validator("role")
    @classmethod
    def validate_role(cls, value):
        if value is not None and value not in {"branch_manager", "staff"}:
            raise ValueError("Role must be Branch Manager or Staff.")
        return value

class LoginIn(BaseModel):
    email: EmailStr
    password: str

class VerifyOtpIn(BaseModel):
    email: EmailStr
    code: str


class ForgotPasswordIn(BaseModel):
    email: EmailStr

class ResetPasswordIn(BaseModel):
    email: EmailStr
    code: str = Field(pattern=r"^\d{6}$")
    password: str = Field(min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be 72 UTF-8 bytes or fewer.")
        return value

class WaybillDispatchIn(BaseModel):
    driver_name: str = Field(min_length=1, max_length=120)
    driver_id: Optional[str] = Field(default="", max_length=32)
    vehicle_plate: str = Field(min_length=1, max_length=32)
    transport_type: Optional[str] = Field(default="", max_length=80)

class ResendIn(BaseModel):
    email: EmailStr

class TierPrice(BaseModel):
    min_qty: int
    price: float

class ProductIn(BaseModel):
    name: str = Field(min_length=1)
    category: str
    city: Optional[str] = ""
    price_per_unit: float = Field(ge=0)
    tier_pricing: List[TierPrice] = []
    moq: int = Field(default=1, ge=1)
    stock: int = Field(default=0, ge=0)
    image: str = ""
    description: Optional[str] = ""
    sku: Optional[str] = ""
    barcode: Optional[str] = ""
    unit: Optional[str] = ""
    external_id: Optional[str] = ""
    discount_exempt: bool = False

class ProductImportRow(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    city: Optional[str] = None
    price_per_unit: Optional[float] = Field(default=None, ge=0)
    tier_pricing: Optional[List[TierPrice]] = None
    moq: Optional[int] = Field(default=None, ge=1)
    stock: Optional[int] = Field(default=None, ge=0)
    image: Optional[str] = None
    description: Optional[str] = None
    sku: Optional[str] = None
    barcode: Optional[str] = None
    unit: Optional[str] = None
    external_id: Optional[str] = None

class OrderItem(BaseModel):
    product_id: str
    name: str
    image: str = ""
    supplier_id: str
    quantity: int = Field(ge=1)
    unit_price: float = Field(ge=0)
    list_price: Optional[float] = Field(default=None, ge=0)  # undiscounted unit price, set server-side

class OrderIn(BaseModel):
    items: List[OrderItem]
    delivery_address: str
    notes: Optional[str] = ""
    delivery_window: Optional[str] = ""
    payment_method: Optional[str] = "cash"  # cash | consignment | bank_transfer; TBC/BOG use hosted checkout endpoints
    branch_id: Optional[str] = Field(default=None, max_length=100)
    card_id: Optional[str] = Field(default=None, max_length=64)

class CartPriceRefreshIn(BaseModel):
    product_ids: List[str] = Field(min_length=1, max_length=200)
    branch_id: Optional[str] = Field(default=None, max_length=100)

    @field_validator("product_ids")
    @classmethod
    def validate_cart_product_ids(cls, values: List[str]) -> List[str]:
        normalized = [value.strip() for value in values if isinstance(value, str) and value.strip()]
        if not normalized or len(normalized) != len(values) or len(set(normalized)) != len(normalized):
            raise ValueError("Product IDs must be non-empty and unique.")
        return normalized


class MinimumOrderSettingsIn(BaseModel):
    enabled: bool
    amount: Optional[Decimal] = Field(default=None, ge=0, le=100000000, decimal_places=2)


class OrderInvoiceShareIn(BaseModel):
    email: Optional[EmailStr] = None

class StoreBranchIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    address: str = Field(min_length=3, max_length=500)
    phone: str = Field(default="", max_length=40)
    city: str = Field(default="", max_length=100)
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lng: Optional[float] = Field(default=None, ge=-180, le=180)
    active: bool = True

    @model_validator(mode="after")
    def validate_coordinate_pair(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both map coordinates are required.")
        return self

    @field_validator("name", "address", "phone", "city")
    @classmethod
    def clean_branch_fields(cls, value: str) -> str:
        return value.strip()

class StoreIntegrationIn(BaseModel):
    software: str = Field(min_length=1, max_length=80)
    location_name: str = Field(default="", max_length=120)

    @field_validator("software", "location_name")
    @classmethod
    def clean_integration_fields(cls, value: str) -> str:
        return value.strip()

class POSSaleItemIn(BaseModel):
    product_id: Optional[str] = Field(default=None, max_length=100)
    sku: Optional[str] = Field(default=None, max_length=100)
    product_name: Optional[str] = Field(default=None, max_length=200)
    quantity: float = Field(gt=0, le=1000000)
    retail_price: float = Field(ge=0, le=100000000)

class POSSaleIn(BaseModel):
    sale_id: str = Field(min_length=1, max_length=160)
    branch_id: str = Field(min_length=1, max_length=100)
    sold_at: datetime
    items: List[POSSaleItemIn] = Field(min_length=1, max_length=100)

class StorePricingAdvisorIn(BaseModel):
    order_id: str = Field(min_length=1, max_length=100)
    product_id: str = Field(min_length=1, max_length=100)
    planned_retail_price: Optional[Decimal] = Field(default=None, ge=0, le=100000000)


class ExternalMarketPriceIn(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    source: str = Field(min_length=2, max_length=120)
    source_url: str = Field(min_length=10, max_length=2048)
    price: Decimal = Field(gt=0, le=100000000)
    currency: str = Field(default="GEL", min_length=3, max_length=3)
    confidence: Decimal = Field(default=Decimal("1"), ge=0, le=1)
    observed_at: datetime

    @field_validator("source_url")
    @classmethod
    def require_https_source(cls, value: str) -> str:
        value = value.strip()
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("Benchmark source URL must use HTTPS.")
        return value

    @field_validator("currency")
    @classmethod
    def normalize_benchmark_currency(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("observed_at")
    @classmethod
    def require_timezone_aware_benchmark_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("observed_at must include a timezone.")
        return value.astimezone(timezone.utc)


class ExternalMarketPriceBatchIn(BaseModel):
    benchmarks: List[ExternalMarketPriceIn] = Field(min_length=1, max_length=500)

class StoreExpenseIn(BaseModel):
    branch_id: str = Field(min_length=1, max_length=100)
    category: str = Field(min_length=1, max_length=80)
    amount: float = Field(gt=0, le=100000000)
    expense_date: datetime
    note: str = Field(default="", max_length=500)

class ManualExternalOrderIn(BaseModel):
    customer_name: str = Field(min_length=1, max_length=160)
    customer_phone: str = Field(default="", max_length=40)
    delivery_address: str = Field(min_length=3, max_length=500)
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lng: Optional[float] = Field(default=None, ge=-180, le=180)
    item_name: str = Field(min_length=1, max_length=200)
    product_id: Optional[str] = Field(default=None, max_length=100)
    quantity: int = Field(default=1, ge=1, le=100000)
    unit_price: float = Field(ge=0)
    notes: Optional[str] = Field(default="", max_length=1000)
    delivery_window: Optional[str] = Field(default="", max_length=120)
    external_order: bool

    @model_validator(mode="after")
    def validate_coordinate_pair(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both map coordinates are required.")
        return self

    @field_validator("customer_name", "delivery_address", "item_name")
    @classmethod
    def validate_manual_order_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Customer, item, and delivery address are required.")
        return value

    @field_validator("external_order")
    @classmethod
    def require_external_order_flag(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Manual orders must be explicitly marked as external/off-app.")
        return value

class DriverIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=5, max_length=40)
    vehicle_plate: str = Field(default="", max_length=32)
    personal_id: str = Field(default="", max_length=32)
    transport_type: str = Field(default="", max_length=80)
    working_days: List[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5], min_length=1, max_length=7)
    active: bool = True

    @field_validator("name", "phone")
    @classmethod
    def validate_driver_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Driver name and phone are required.")
        return value

    @field_validator("phone")
    @classmethod
    def validate_driver_phone(cls, value: str) -> str:
        if len(re.sub(r"\D", "", value)) < 5:
            raise ValueError("Enter a valid driver phone number.")
        return value

    @field_validator("vehicle_plate")
    @classmethod
    def validate_vehicle_plate(cls, value: str) -> str:
        return value.strip()

    @field_validator("working_days")
    @classmethod
    def validate_working_days(cls, value: List[int]) -> List[int]:
        if any(day < 1 or day > 7 for day in value) or len(set(value)) != len(value):
            raise ValueError("Working days must be unique weekdays numbered from 1 to 7.")
        return sorted(value)

class DeliveryRouteIn(BaseModel):
    origin_lat: Optional[float] = Field(default=None, ge=-90, le=90)
    origin_lon: Optional[float] = Field(default=None, ge=-180, le=180)
    order_ids: Optional[List[str]] = Field(default=None, min_length=1, max_length=24)
    replace_route_ids: List[str] = Field(default_factory=list, max_length=100)

class RouteStopOrderIn(BaseModel):
    stop_order: List[str] = Field(min_length=1, max_length=24)

    @field_validator("stop_order")
    @classmethod
    def validate_stop_order(cls, stop_order: List[str]) -> List[str]:
        if any(not order_id.strip() for order_id in stop_order) or len(set(stop_order)) != len(stop_order):
            raise ValueError("Route stop order must contain unique delivery IDs.")
        return stop_order

class TrafficRouteIn(BaseModel):
    geometry: List[tuple[float, float]] = Field(min_length=1, max_length=10000)
    stop_order: List[str] = Field(min_length=1, max_length=24)
    distance_meters: int = Field(ge=0)
    duration_seconds: int = Field(ge=0)

    @field_validator("geometry")
    @classmethod
    def validate_route_geometry(cls, points: List[tuple[float, float]]) -> List[tuple[float, float]]:
        if any(not -180 <= lon <= 180 or not -90 <= lat <= 90 for lon, lat in points):
            raise ValueError("Route geometry contains invalid coordinates.")
        return points

    @field_validator("stop_order")
    @classmethod
    def validate_stop_order(cls, stop_order: List[str]) -> List[str]:
        if any(not order_id.strip() for order_id in stop_order) or len(set(stop_order)) != len(stop_order):
            raise ValueError("Route stop order must contain unique delivery IDs.")
        return stop_order

class LiveRouteReplanIn(BaseModel):
    origin_lat: float = Field(ge=-90, le=90)
    origin_lon: float = Field(ge=-180, le=180)
    traffic_route: TrafficRouteIn

class RouteAssignmentIn(BaseModel):
    driver_id: str = Field(min_length=1, max_length=100)
    scheduled_at: datetime
    traffic_route: Optional[TrafficRouteIn] = None
    replace_route_ids: List[str] = Field(default_factory=list, max_length=100)

    @field_validator("scheduled_at")
    @classmethod
    def validate_route_schedule(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("A timezone-aware scheduled date and time are required.")
        if value <= datetime.now(timezone.utc):
            raise ValueError("The route schedule must be in the future.")
        return value

class StatusUpdate(BaseModel):
    status: str
    reason: Optional[str] = Field(default=None, max_length=300)

class BulkStatusIn(BaseModel):
    order_ids: List[str] = Field(min_length=1, max_length=200)
    status: str
    reason: Optional[str] = Field(default=None, max_length=300)

class BulkAssignDriverIn(BaseModel):
    order_ids: List[str] = Field(min_length=1, max_length=200)
    driver_id: str

class DriverDeliverIn(BaseModel):
    payment: str = "cash"

    @field_validator("payment")
    @classmethod
    def validate_driver_payment(cls, value: str) -> str:
        if value not in {"cash", "credit"}:
            raise ValueError("Payment must be cash or credit.")
        return value


class DriverLocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    accuracy_meters: Optional[float] = Field(default=None, ge=0, le=2000)

class StoreCreditTermsIn(BaseModel):
    consignment_enabled: Optional[bool] = None
    credit_limit: Optional[Decimal] = Field(default=None, ge=0, le=100000000, decimal_places=2)
    payment_due_days: Optional[int] = Field(default=None, ge=1, le=365, strict=True)

    @field_validator("credit_limit", "payment_due_days", mode="before")
    @classmethod
    def blank_credit_terms_are_unlimited(cls, value):
        return None if value is None or (isinstance(value, str) and not value.strip()) else value

class StoreOrderBlockIn(BaseModel):
    reason_code: str = Field(min_length=1, max_length=24)
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason_code")
    @classmethod
    def validate_reason_code(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"debt", "overdue", "other"}:
            raise ValueError("Reason must be debt, overdue, or other.")
        return value

class StoreOrderBlockIn(BaseModel):
    reason_code: str = Field(min_length=1, max_length=24)
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason_code")
    @classmethod
    def validate_reason_code(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"debt", "overdue", "other"}:
            raise ValueError("Reason must be debt, overdue, or other.")
        return value

class OrderPaymentIn(BaseModel):
    amount: float = Field(gt=0, le=100000000)
    method: str
    reference: str = Field(default="", max_length=160)
    note: str = Field(default="", max_length=500)

    @field_validator("method")
    @classmethod
    def validate_payment_method(cls, value: str) -> str:
        if value not in {"cash", "bank_transfer"}:
            raise ValueError("Payment method must be cash or bank transfer.")
        return value


RETURN_REASONS = ("damaged", "wrong_item", "expired", "quality_issue", "other")


class ReturnRequestIn(BaseModel):
    order_id: str = Field(min_length=1, max_length=100)
    product_id: str = Field(min_length=1, max_length=100)
    quantity: int = Field(ge=1, le=100000)
    reason: str
    comment: str = Field(default="", max_length=1000)

    @field_validator("reason")
    @classmethod
    def validate_return_reason(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in RETURN_REASONS:
            raise ValueError("Unsupported return reason.")
        return value


class ReturnDecisionIn(BaseModel):
    decision: str
    comment: str = Field(default="", max_length=1000)

    @field_validator("decision")
    @classmethod
    def validate_return_decision(cls, value: str) -> str:
        value = value.strip().upper()
        if value not in {"APPROVED", "REJECTED"}:
            raise ValueError("Decision must be APPROVED or REJECTED.")
        return value

class MessageIn(BaseModel):
    to_id: str
    text: str
    order_id: Optional[str] = ""

class ContactIn(BaseModel):
    contact_id: Optional[str] = Field(default=None, max_length=100)
    name: str = Field(min_length=1, max_length=160)
    phone: str = Field(default="", max_length=40)
    role: str = Field(default="other", max_length=40)
    kind: str = Field(default="manual", max_length=20)

    @field_validator("name", "phone", "role", "kind")
    @classmethod
    def clean_contact_text(cls, value: str) -> str:
        return value.strip()

class ProfileIn(BaseModel):
    name: Optional[str] = None
    business_name: Optional[str] = None
    email: Optional[EmailStr] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    city: Optional[str] = None
    cities: Optional[List[str]] = None
    identification_number: Optional[str] = None
    establishment_type: Optional[str] = None
    establishment_type_other: Optional[str] = None
    category: Optional[str] = None
    category_ids: Optional[List[str]] = None
    business_sectors: Optional[List[str]] = None
    card_number: Optional[str] = None
    card_expiry: Optional[str] = None
    bank_name: Optional[str] = None
    iban: Optional[str] = None
    bank_accounts: Optional[List[Dict[str, str]]] = None
    accountant_email: Optional[str] = None
    vat_registered: Optional[bool] = None

    @field_validator("cities")
    @classmethod
    def validate_cities_list(cls, v):
        return None if v is None else _validate_cities(v)

    @field_validator("city")
    @classmethod
    def validate_single_city(cls, v):
        return None if v is None else ((_validate_cities(v, allow_all=False) or [""])[0] if v else "")

    @field_validator("iban")
    @classmethod
    def validate_profile_iban(cls, value):
        return None if value is None else _validate_iban(value)

class CommissionIn(BaseModel):
    enabled: bool = True
    customCommissionType: Optional[str] = None   # percent | fixed
    customCommissionValue: Optional[float] = Field(default=None, ge=0, le=1000000)
    commissionPayer: Optional[str] = None        # supplier | retailer | split


class SettingsIn(BaseModel):
    fee_type: str = "percent"       # percent | fixed
    fee_value: Optional[float] = Field(default=None, ge=0, le=100)
    fee_payer: str = "supplier"     # supplier | retailer | split
    issuer_name: Optional[str] = None
    issuer_tax_id: Optional[str] = None
    issuer_iban: Optional[str] = None
    billing_overdue_limit: Optional[float] = Field(default=None, ge=0, le=100000000)
    billing_overdue_days: Optional[int] = Field(default=None, ge=0, le=365)
    billing_reminder_days: Optional[int] = Field(default=None, ge=0, le=30)
    payment_provider: Optional[str] = None          # tbc | bog | stripe
    payment_client_id: Optional[str] = Field(default=None, max_length=200)
    payment_secret: Optional[str] = Field(default=None, max_length=500)  # write-only; blank keeps the stored secret

PLATFORM_FEE_PERCENT = 3.0
SECRET_SETTING_FIELDS = ("payment_secret_enc",)


def _settings_cipher():
    from cryptography.fernet import Fernet
    key = os.environ.get("PAYMENT_SETTINGS_KEY", "").strip()
    if not key:
        key = base64.urlsafe_b64encode(hashlib.sha256(("payment-settings:" + JWT_SECRET).encode()).digest()).decode()
    return Fernet(key.encode())


def encrypt_secret(value: str) -> str:
    return _settings_cipher().encrypt(value.encode()).decode()


def decrypt_secret(token: str) -> str:
    try:
        return _settings_cipher().decrypt(token.encode()).decode()
    except Exception:
        return ""


def public_settings(s: dict, include_sensitive: bool = False) -> dict:
    """Settings safe to return to clients: the gateway secret is never exposed."""
    out = {k: v for k, v in s.items() if k not in SECRET_SETTING_FIELDS}
    out.pop("payment_split_enabled", None)
    if not include_sensitive:
        out.pop("issuer_iban", None)
        out.pop("fee_history", None)
        out.pop("fee_rate_source", None)
    out["payment_secret_set"] = bool(s.get("payment_secret_enc"))
    out.setdefault("payment_provider", "tbc")
    out.setdefault("payment_client_id", "")
    return out


def gateway_credentials(settings: dict, gateway: str) -> Optional[dict]:
    """Admin-stored credentials for the gateway, or None to use environment configuration."""
    if settings.get("payment_provider") != gateway:
        return None
    client_id = (settings.get("payment_client_id") or "").strip()
    secret = decrypt_secret(settings.get("payment_secret_enc") or "")
    if not client_id or not secret:
        return None
    return {"client_id": client_id, "client_secret": secret}


def is_external_order(o: dict) -> bool:
    return o.get("source") == "external" or bool(o.get("external_order"))


COMMISSION_ORDER_FIELDS = (
    "service_fee", "fee_payer", "fee_type", "fee_value", "fee_source", "commission_rate",
    "commission_gross_amount", "commission_amount",
    "commission_status", "commission_settled", "supplier_payout", "platform_split",
)


def hide_commission_from_store(order: dict) -> dict:
    return {key: value for key, value in order.items() if key not in COMMISSION_ORDER_FIELDS}


def commission_breakdown(order: dict) -> dict:
    """Base amount, platform commission and the distributor's net amount; for distributor/admin views only."""
    base = moneylib.q(order.get("total"))
    raw_fee = order.get("commission_amount")
    fee = moneylib.q(raw_fee if raw_fee is not None else order.get("service_fee"))
    return {
        "base_amount": moneylib.as_json(base),
        "commission": moneylib.as_json(fee),
        "fee_type": order.get("fee_type"),
        "fee_value": order.get("fee_value"),
        "fee_payer": order.get("fee_payer"),
    }


class CategoryIn(BaseModel):
    name: str


def mask_card(number: str) -> str:
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    return digits[-4:] if len(digits) >= 4 else ""


GEORGIAN_BANKS = [
    "საქართველოს ბანკი", "თიბისი ბანკი", "ლიბერთი ბანკი", "პროკრედიტ ბანკი",
    "ტერაბანკი", "ბაზისბანკი", "კრედო ბანკი", "ხალიკ ბანკი", "ვითიბი ბანკი",
]


def _validate_bank_name(value) -> str:
    v = (value or "").strip()
    if v and v not in GEORGIAN_BANKS:
        raise HTTPException(422, "აირჩიეთ ბანკი სიიდან")
    return v


def _validate_iban(value) -> str:
    v = re.sub(r"\s+", "", value or "").upper()
    if not v:
        raise HTTPException(422, "IBAN სავალდებულოა.")
    if not re.fullmatch(r"[A-Z0-9]+", v) or not v.startswith("GE"):
        raise HTTPException(422, "ანგარიშის ნომერი არ შეესაბამება საქართველოს IBAN-ის ფორმატს.")
    if len(v) != 22 or not re.fullmatch(r"GE\d{2}[A-Z]{2}\d{16}", v):
        raise HTTPException(422, "ანგარიშის ნომერი არ შეესაბამება საქართველოს IBAN-ის ფორმატს.")
    rearranged = v[4:] + v[:4]
    remainder = 0
    for character in rearranged:
        expanded = str(ord(character) - 55) if character.isalpha() else character
        for digit in expanded:
            remainder = (remainder * 10 + int(digit)) % 97
    if remainder != 1:
        raise HTTPException(422, "შეყვანილი IBAN არასწორია. შეამოწმეთ ანგარიშის ნომერი და სცადეთ ხელახლა.")
    return v

async def get_settings() -> dict:
    s = await db.settings.find_one({"id": "platform"}, {"_id": 0})
    if not s:
        s = {"id": "platform", "fee_type": "percent", "fee_value": PLATFORM_FEE_PERCENT,
             "fee_payer": "supplier", "fee_rate_source": "default", "fee_history": []}
        await db.settings.insert_one(dict(s))
    changed = {}
    try:
        configured_rate = float(s.get("fee_value"))
        rate_is_valid = 0 <= configured_rate <= 100 and s.get("fee_type") == "percent"
    except (TypeError, ValueError):
        configured_rate, rate_is_valid = PLATFORM_FEE_PERCENT, False
    if not rate_is_valid:
        s.update(fee_type="percent", fee_value=PLATFORM_FEE_PERCENT, fee_rate_source="default")
        changed.update(fee_type="percent", fee_value=PLATFORM_FEE_PERCENT, fee_rate_source="default")
    else:
        legacy_source = "default" if configured_rate == PLATFORM_FEE_PERCENT else "admin"
        s["fee_rate_source"] = s.get("fee_rate_source") or legacy_source
        changed["fee_rate_source"] = s["fee_rate_source"]
    s["fee_payer"] = "supplier"
    changed["fee_payer"] = "supplier"
    if not isinstance(s.get("fee_history"), list):
        s["fee_history"] = []
        changed["fee_history"] = []
    if changed:
        await db.settings.update_one({"id": "platform"}, {"$set": changed})
    return _decrypt_sensitive_fields(s)

def compute_fee(total: float, s: dict) -> float:
    if s["fee_type"] == "fixed":
        return moneylib.as_json(moneylib.q(s["fee_value"]))
    return moneylib.as_json(moneylib.percent_of(total, s["fee_value"]))


def resolve_commission(settings: dict, store: Optional[dict], supplier: Optional[dict]) -> dict:
    """Use an explicitly configured distributor rate, otherwise the platform rate."""
    try:
        rate = float(settings.get("fee_value", PLATFORM_FEE_PERCENT))
        if not 0 <= rate <= 100 or settings.get("fee_type", "percent") != "percent":
            rate = PLATFORM_FEE_PERCENT
    except (TypeError, ValueError):
        rate = PLATFORM_FEE_PERCENT
    source = "platform"
    if supplier and supplier.get("platform_commission_rate") is not None:
        rate = float(supplier["platform_commission_rate"])
        if not math.isfinite(rate) or not 0 <= rate <= 100:
            raise HTTPException(500, "Distributor commission rate is invalid.")
        source = "supplier"
    return {
        "fee_type": "percent", "fee_value": rate,
        "fee_payer": "supplier", "fee_source": source,
    }


PRODUCT_LINK_TYPES = {"product_offer", "promo", "promo_expiring"}


async def notify(user_id: str, text: str, ntype: str = "info", order_id: Optional[str] = None,
                 invoice_id: Optional[str] = None, notification_id: Optional[str] = None,
                 product_id: Optional[str] = None, distributor_id: Optional[str] = None,
                 negotiation_id: Optional[str] = None, broadcast_id: Optional[str] = None,
                 expires_at: Optional[str] = None, session=None, schedule_push: bool = True):
    notification = {
        "id": notification_id or str(uuid.uuid4()), "user_id": user_id, "text": text,
        "type": ntype, "read": False, "created_at": now_iso()
    }
    if order_id:
        notification["order_id"] = order_id
    if invoice_id:
        notification["invoice_id"] = invoice_id
    if product_id:
        notification["product_id"] = product_id
        if ntype in PRODUCT_LINK_TYPES:
            notification["productId"] = product_id
    if distributor_id:
        notification["distributor_id"] = distributor_id
        if ntype in PRODUCT_LINK_TYPES:
            notification["distributorId"] = distributor_id
    if negotiation_id:
        notification["negotiation_id"] = negotiation_id
    if broadcast_id:
        notification["broadcast_id"] = broadcast_id
    if expires_at is not None:
        notification["expires_at"] = expires_at
    if notification_id:
        result = await db.notifications.update_one(
            {"id": notification_id}, {"$setOnInsert": notification}, upsert=True,
            **({"session": session} if session is not None else {}),
        )
        is_new = result.upserted_id is not None
    else:
        await db.notifications.insert_one(notification, **({"session": session} if session is not None else {}))
        is_new = True
    if is_new and schedule_push:
        web_push.schedule(db, notification)
    return notification if is_new else None

def clean(doc):
    doc.pop("_id", None)
    return doc


ADMIN_ONLY_USER_FIELDS = {
    "admin_note", "special_terms", "individual_terms", "profile_updated_at", "profile_updated_by",
    "account_status_history", "status_updated_by", "platform_commission_history",
}


def public_user_document(document: dict, *, include_admin_fields: bool = False) -> dict:
    user = _decrypt_sensitive_fields(dict(document))
    for field in ("_id", "password_hash", "otp_code_hash", "card_token", "payment_cards", "card_sim_status",
                  "card_verified", "card_brand", "card_last4", "card_expiry", "card_name"):
        user.pop(field, None)
    if not include_admin_fields:
        for field in ADMIN_ONLY_USER_FIELDS:
            user.pop(field, None)
    return user


ALL_CITY_TOKENS = {"all", "all cities", "ყველა", "ყველა ქალაქი"}

# Latin spellings (legacy data) map onto the canonical Georgian city names used by the UI lists.
CITY_ALIASES = {
    "tbilisi": "თბილისი", "batumi": "ბათუმი", "kutaisi": "ქუთაისი", "rustavi": "რუსთავი",
    "gori": "გორი", "khashuri": "ხაშური", "zugdidi": "ზუგდიდი", "poti": "ფოთი",
    "senaki": "სენაკი", "telavi": "თელავი", "akhaltsikhe": "ახალციხე",
    "kobuleti": "ქობულეთი", "ozurgeti": "ოზურგეთი", "marneuli": "მარნეული",
}


GEORGIAN_CITIES = [
    "თბილისი", "ბათუმი", "ქუთაისი", "რუსთავი", "გორი", "ზუგდიდი", "ფოთი", "ხაშური", "სამტრედია",
    "სენაკი", "ზესტაფონი", "მარნეული", "თელავი", "ახალციხე", "ქობულეთი", "ოზურგეთი", "კასპი",
    "ჭიათურა", "წყალტუბო", "საგარეჯო", "გარდაბანი", "ბორჯომი", "თერჯოლა", "ახალქალაქი", "ქარელი",
    "ლანჩხუთი", "დუშეთი", "მცხეთა", "საჩხერე", "დედოფლისწყარო", "ლაგოდეხი", "ახმეტა", "ყვარელი",
    "გურჯაარი", "სიღნაღი", "წნორი", "თიანეთი", "ბოლნისი", "დმანისი", "წალკა", "თეთრიწყარო",
    "ახალგორი", "ბაღდათი", "ვანი", "ტყიბული", "ხონი", "წალენჯიხა", "ხობი", "აბაშა", "მარტვილი",
    "ჩოხატაური", "ხელვაჩაური", "ქედა", "შუახევი", "ხულო", "კარელი", "ადიგენი", "ასპინძა",
    "ამბროლაური", "ონი", "ცაგერი", "ლენტეხი", "მესტია", "ნინოწმინდა", "ბაკურიანი", "გუდაური",
    "ყაზბეგი", "ჯავა",
]
_GEORGIAN_CITIES_CF = {c.casefold(): c for c in GEORGIAN_CITIES}


def _canon_city(value) -> str:
    clean = " ".join(str(value or "").split())
    return CITY_ALIASES.get(clean.casefold(), clean)


def _validate_cities(values, allow_all: bool = True) -> List[str]:
    """Strict server-side check: every value must be a known Georgian city (or 'All')."""
    if isinstance(values, str):
        values = [values]
    out = []
    for value in values or []:
        city = _canon_city(value)
        if not city:
            continue
        if city.casefold() in ALL_CITY_TOKENS:
            if not allow_all:
                raise ValueError("'All' is not allowed here")
            return ["All"]
        known = _GEORGIAN_CITIES_CF.get(city.casefold())
        if not known:
            raise ValueError(f"Unknown city: {city}")
        if known not in out:
            out.append(known)
    return out


def _parse_city_filter(city: Optional[str] = None, cities: Optional[str] = None) -> List[str]:
    """Merge the legacy single `city` param and comma-separated `cities` into canonical names ('All' dropped)."""
    raw = [*str(cities or "").split(","), *str(city or "").split(",")]
    out = []
    for value in raw:
        value = _canon_city(value)
        if value and value.casefold() not in ALL_CITY_TOKENS and value.casefold() not in {c.casefold() for c in out}:
            out.append(value)
    return out


def _normalize_service_cities(cities, fallback_city=None) -> List[str]:
    if isinstance(cities, str):
        cities = [cities]
    values = cities if isinstance(cities, list) else []
    cleaned = []
    for value in values:
        city = _canon_city(value)
        if city:
            cleaned.append(city)
    if not cleaned and fallback_city:
        fallback = _canon_city(fallback_city)
        if fallback:
            cleaned.append(fallback)
    if any(city.casefold() in ALL_CITY_TOKENS for city in cleaned):
        return ["All"]
    unique = {}
    for city in cleaned:
        unique.setdefault(city.casefold(), city)
    return list(unique.values())


def _supplier_cities(supplier: dict) -> List[str]:
    return _normalize_service_cities(supplier.get("cities"), supplier.get("city"))


def _supplier_serves_any_city(supplier: dict, cities: List[str]) -> bool:
    return not cities or any(_supplier_serves_city(supplier, c) for c in cities)


def _supplier_serves_city(supplier: dict, city: Optional[str]) -> bool:
    requested = _canon_city(city).casefold()
    if not requested or requested in ALL_CITY_TOKENS:
        return True
    supplied = _supplier_cities(supplier)
    return any(value.casefold() == "all" or value.casefold() == requested for value in supplied)


# ---------- auth ----------
log = logging.getLogger("distro.auth")

DISPOSABLE_DOMAINS = {
    "mailinator.com", "yopmail.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "temp-mail.org", "trashmail.com", "getnada.com", "dispostable.com", "sharklasers.com",
    "fakeinbox.com", "maildrop.cc", "throwawaymail.com", "mailnesia.com", "mohmal.com",
    "emailondeck.com", "spam4.me", "guerrillamailblock.com", "grr.la", "tmpmail.org",
}


def is_disposable_email(email: str) -> bool:
    return email.rsplit("@", 1)[-1].lower() in DISPOSABLE_DOMAINS


def gen_otp() -> str:
    return f"{random.randint(0, 999999):06d}"


def hash_otp(code: str) -> str:
    return hashlib.sha256((code.strip() + JWT_SECRET).encode()).hexdigest()


def normalize_georgian_phone(value: str) -> str:
    phone = re.sub(r"[\s()-]", "", str(value or ""))
    if not re.fullmatch(r"\+9955\d{8}", phone):
        raise ValueError("Phone number must use the Georgian mobile format +9955XXXXXXXX.")
    return phone


@api.post("/phone-otp")
async def request_phone_otp():
    raise HTTPException(410, {
        "code": "PHONE_OTP_UNAVAILABLE",
        "message": "Phone verification is not implemented. Email verification is used for registration.",
    })


@api.post("/verify-otp")
async def verify_phone_otp():
    raise HTTPException(410, {
        "code": "PHONE_OTP_UNAVAILABLE",
        "message": "Phone verification is not implemented. No phone number was verified.",
    })


async def issue_otp(email: str, name: str) -> bool:
    existing = await db.email_otps.find_one({"email": email})
    if existing and existing.get("last_sent"):
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(existing["last_sent"])).total_seconds()
        except (TypeError, ValueError):
            elapsed = 45
        if elapsed < 45:
            return existing.get("delivery_status") == "sent"
    code = gen_otp()
    await db.email_otps.update_one({"email": email}, {"$set": {
        "email": email, "code_hash": hash_otp(code),
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        "attempts": 0, "last_sent": now_iso(), "delivery_status": "pending",
    }}, upsert=True)
    if os.environ.get("APP_ENV", "").strip().lower() in {"development", "dev", "test", "testing"}:
        log.info(f"[OTP] Verification code for {email}: {code}")
    delivered = await try_send_email(
        to=email, subject="Your Distro Logistics verification code", html=otp_email_html(code, name),
    )
    if not delivered:
        await db.email_otps.update_one({"email": email}, {"$set": {
            "code_hash": hash_otp(gen_otp()), "attempts": 5, "delivery_status": "failed",
        }})
        log.error("Verification OTP delivery failed for %s", email)
        return False
    await db.email_otps.update_one({"email": email}, {"$set": {"delivery_status": "sent"}})
    return bool(delivered)


@api.post("/auth/register")
async def register(body: RegisterIn, request: Request):
    email = body.email.lower()
    if body.role not in ("retailer", "supplier"):
        raise HTTPException(400, "Invalid role")
    category_ids, category_names = await _resolve_supplier_categories(body.category_ids if body.role == "supplier" else [])
    if is_disposable_email(email):
        raise HTTPException(400, "Disposable or temporary email addresses are not allowed.")
    if await db.users.find_one({"email": email}):
        raise HTTPException(400, "Email already registered")
    if not (body.identification_number or "").strip():
        raise HTTPException(400, "Identification number is required")
    if not body.accept_terms:
        raise HTTPException(400, "You must accept the Terms of Service and Privacy Policy to create an account.")
    if body.role == "supplier" and not body.accept_distributor_agreement:
        raise HTTPException(400, "You must accept the Distributor Agreement to create a supplier account.")
    document_versions = {
        "terms": "2026-12-02",
        "privacy": "2026-12-02",
        "distributor_agreement": "2026-12-02",
    }
    terms_version = document_versions["terms"]
    accepted_at = now_iso()
    xff = request.headers.get("x-forwarded-for", "")
    client_ip = xff.split(",")[0].strip() if xff else (request.client.host if request.client else "")
    uid = str(uuid.uuid4())
    user = {
        "id": uid, "email": email, "password_hash": hash_password(body.password),
        "name": body.name, "role": body.role, "business_name": body.business_name or body.name,
        "address": body.address or "", "phone": body.phone or "",
        "otp_code_hash": None, "city": _canon_city(body.city),
        "cities": _normalize_service_cities(body.cities, body.city) if body.role == "supplier" else [],
        "identification_number": body.identification_number.strip(),
        "establishment_type": body.establishment_type or "",
        "establishment_type_other": body.establishment_type_other or "",
        "category": ", ".join(category_names) if category_names else (body.category or ""),
        "category_ids": category_ids,
        "business_sectors": body.business_sectors if body.role == "supplier" else [],
        "servedSectors": body.business_sectors if body.role == "supplier" else [],
        "bank_name": _validate_bank_name(body.bank_name) if body.bank_name else "",
        "iban": _validate_iban(body.iban),
        "vat_registered": body.vat_registered,
        "status": "pending",
        "email_verified": False,
        "terms_accepted": True, "terms_accepted_at": accepted_at,
        "terms_accepted_ip": client_ip, "terms_version": terms_version,
        "privacy_acknowledged_at": accepted_at, "privacy_version": document_versions["privacy"],
        "privacy_acknowledged_ip": client_ip,
        "created_at": now_iso(),
    }
    if body.role == "supplier":
        user.update({
            "distributor_agreement_accepted_at": accepted_at,
            "distributor_agreement_version": document_versions["distributor_agreement"],
            "distributor_agreement_accepted_ip": client_ip,
        })
    if body.role == "retailer":
        user.update({"store_access_role": "global_admin", "branch_role": "Global Admin"})
        user["entityGroup"] = _entity_group_for_type(body.establishment_type)
        user["is_retail"] = user["entityGroup"] == "RETAIL"
    await db.users.insert_one(_encrypt_sensitive_fields(user))
    await _ensure_admin_contacts(uid)
    accepted_documents = ["terms", "privacy"]
    if body.role == "supplier":
        accepted_documents.append("distributor_agreement")
    for document_key in accepted_documents:
        acceptance = {
            "id": str(uuid.uuid4()), "user_id": uid, "email": email, "role": body.role,
            "document_key": document_key,
            "document_version": document_versions[document_key],
            "terms_version": terms_version,
            "accepted_at": accepted_at, "ip": client_ip,
            "user_agent": request.headers.get("user-agent", ""),
        }
        if document_key == "distributor_agreement":
            acceptance["parties"] = {
                "platform": {
                    "name": "DistroLogistics",
                    "identification_number": "01117060080",
                    "phone": "514070015",
                    "email": "distrologistics1@gmail.com",
                    "registered_address_reference": "Public registry record for identification number 01117060080",
                },
                "supplier": {
                    "business_name": user["business_name"],
                    "identification_number": user["identification_number"],
                    "representative_name": user["name"],
                    "email": user["email"],
                    "phone": user["phone"],
                    "address": user["address"],
                },
            }
        await db.terms_acceptances.insert_one(acceptance)
    email_sent = bool(await issue_otp(email, body.name))
    await record_account_activity(uid, "registered", uid)
    return {"verification_required": True, "email": email, "email_sent": email_sent}


@api.post("/auth/verify-otp")
async def verify_otp(body: VerifyOtpIn):
    email = body.email.lower()
    rec = await db.email_otps.find_one({"email": email})
    user = await db.users.find_one({"email": email})
    if not rec or not user:
        raise HTTPException(400, "No pending verification for this email")
    if datetime.fromisoformat(rec["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(400, "Code expired. Please request a new one.")
    if rec.get("attempts", 0) >= 5:
        raise HTTPException(429, "Too many attempts. Please request a new code.")
    if not secrets.compare_digest(rec["code_hash"], hash_otp(body.code)):
        await db.email_otps.update_one({"email": email}, {"$inc": {"attempts": 1}})
        raise HTTPException(400, "Invalid verification code")
    await db.users.update_one({"id": user["id"]}, {"$set": {"email_verified": True}})
    await db.email_otps.delete_one({"email": email})
    if user["role"] in ("supplier", "retailer") and user.get("status", "active") == "pending":
        for a in await db.users.find({"role": "admin"}).to_list(10):
            account_type = "მომწოდებელი" if user["role"] == "supplier" else "ბიზნეს ობიექტი"
            await notify(a["id"], f"დასადასტურებლად ახალი {account_type} დარეგისტრირდა: „{user['business_name']}“", "approval")
    if user.get("status", "active") != "active" and not suspended_supplier_owner(user):
        return {
            "approval_pending": True,
            "message": (
                "თქვენი რეგისტრაცია მიღებულია. მიმდინარეობს ადმინისტრაციული შემოწმება. ანგარიშის გააქტიურების შემდეგ მიიღებთ შეტყობინებას."
                if user.get("status") == "pending" else "თქვენი ანგარიში არ არის აქტიური. დაუკავშირდით ადმინისტრაციას."
            ),
        }
    await ensure_account_access(user)
    if user["role"] == "supplier":
        user.setdefault("supplier_access_role", "branch_manager" if user.get("supplier_id") else "global_admin")
        user["branch_role"] = "Branch Manager" if user["supplier_access_role"] == "branch_manager" else "Global Admin"
    elif user["role"] == "retailer":
        user.setdefault("store_access_role", "global_admin")
        user["branch_role"] = {"global_admin": "Global Admin", "branch_manager": "Branch Manager",
                               "staff": "Staff"}.get(user["store_access_role"], "Staff")
        user["permissions"] = effective_store_permissions(user)
    token = create_token(user["id"], user)
    u = public_user_document(user)
    u["email_verified"] = True
    return {"token": token, "user": u}


@api.post("/auth/resend-otp")
async def resend_otp(body: ResendIn):
    email = body.email.lower()
    user = await db.users.find_one({"email": email})
    if not user:
        raise HTTPException(404, "Email not found")
    if user.get("email_verified"):
        raise HTTPException(400, "Email already verified")
    rec = await db.email_otps.find_one({"email": email})
    if rec and rec.get("last_sent"):
        if (datetime.now(timezone.utc) - datetime.fromisoformat(rec["last_sent"])).total_seconds() < 45:
            raise HTTPException(429, "Please wait a moment before requesting another code.")
    if not await issue_otp(email, user.get("name", "")):
        raise HTTPException(503, "Verification email could not be sent. Please try again later.")
    return {"sent": True, "email": email}


async def authenticate_login_credentials(body: LoginIn, request: Request) -> dict:
    throttle_email = login_throttle.normalize_email(body.email)
    network = login_throttle.client_network(
        request.headers.get("x-forwarded-for"), request.client.host if request.client else None,
        login_throttle.config()["proxy_hops"],
    )
    retry_after = await login_throttle.blocked_seconds(db, network, throttle_email)
    if retry_after:
        raise HTTPException(
            429, "Too many login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )
    user = await db.users.find_one({"email": body.email.lower()})
    # Same bcrypt cost whether or not the account exists, so response time does not reveal it.
    password_ok = verify_password(body.password, user["password_hash"] if user else _DUMMY_PASSWORD_HASH)
    if not user or not password_ok:
        await login_throttle.record_failure(db, network, throttle_email)
        if user:
            await record_account_activity(user["id"], "authentication_failed", user["id"])
        raise HTTPException(401, "Invalid email or password")
    await login_throttle.record_success(db, network, throttle_email)
    return user


@api.post("/auth/account-notifications")
async def account_notifications(
    body: LoginIn, request: Request, response: Response,
    skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
):
    user = await authenticate_login_credentials(body, request)
    if user.get("email_verified") is not True:
        raise HTTPException(403, "Email verification is required.")
    await record_account_activity(user["id"], "account_notifications_viewed", user["id"])
    response.headers["Cache-Control"] = "no-store"
    query = {"user_id": user["id"], "type": "account"}
    notifications = await db.notifications.find(
        query, {"_id": 0, "id": 1, "type": 1, "text": 1, "created_at": 1, "read": 1}
    ).sort("created_at", -1).skip(skip).limit(limit).to_list(limit)
    return {"notifications": notifications, "total": await db.notifications.count_documents(query)}


@api.post("/auth/login")
async def login(body: LoginIn, request: Request):
    user = await authenticate_login_credentials(body, request)
    if user.get("email_verified") is not True:
        if not await issue_otp(user["email"], user.get("name", "")):
            raise HTTPException(503, "Verification email could not be sent. Please try again later.")
        raise HTTPException(403, "EMAIL_NOT_VERIFIED")
    if (user.get("role") in ("supplier", "retailer")
            and user.get("status", "active") != "active"
            and not suspended_supplier_owner(user)):
        await record_account_activity(user["id"], "login_denied_inactive", user["id"])
        status = user.get("status", "pending")
        if status == "rejected":
            raise HTTPException(403, {"code": "ACCOUNT_REJECTED", "reason": user.get("status_reason", "")})
        if status == "blocked":
            raise HTTPException(403, "This account is blocked.")
        if status == "suspended":
            raise HTTPException(403, "This account is suspended.")
        raise HTTPException(403, "ACCOUNT_APPROVAL_PENDING")
    await ensure_account_access(user)
    if user.get("role") == "retailer" and user.get("active") is False:
        raise HTTPException(403, "Store staff account is inactive.")
    if user.get("role") == "supplier" and user.get("active") is False and not suspended_supplier_owner(user):
        raise HTTPException(403, "Distributor staff account is inactive.")
    if user.get("must_change_password"):
        raise HTTPException(403, {"code": "PASSWORD_RESET_REQUIRED", "email": user["email"]})
    if user.get("role") == "supplier":
        user.setdefault("supplier_access_role", "branch_manager" if user.get("supplier_id") else "global_admin")
        if user["supplier_access_role"] == "branch_manager" and not user.get("assigned_branch_id"):
            raise HTTPException(403, "A branch manager must be assigned to a warehouse.")
        user["branch_role"] = "Branch Manager" if user["supplier_access_role"] == "branch_manager" else "Global Admin"
    elif user.get("role") == "retailer":
        user.setdefault("store_access_role", "global_admin")
        user["branch_role"] = {
            "global_admin": "Global Admin",
            "branch_manager": "Branch Manager",
            "staff": "Staff",
        }.get(user["store_access_role"], "Staff")
        user["permissions"] = effective_store_permissions(user)
    token = create_token(user["id"], user)
    await record_account_activity(user["id"], "login_succeeded", user["id"])
    return {"token": token, "user": public_user_document(user)}


@api.post("/auth/staff-first-password")
async def staff_first_password(body: StaffFirstPasswordIn):
    email = body.email.lower()
    user = await db.users.find_one({
        "email": email, "role": {"$in": ["supplier", "retailer"]}, "must_change_password": True,
    })
    if not user or not verify_password(body.temporary_password, user.get("password_hash", "")):
        raise HTTPException(401, "Invalid invitation credentials.")
    if user.get("email_verified") is not True:
        raise HTTPException(403, "EMAIL_NOT_VERIFIED")
    await ensure_account_access(user)
    if user["role"] == "supplier" and (
        user.get("active") is False or not user.get("assigned_branch_id")
    ):
        raise HTTPException(403, "This distributor invitation is inactive or has no assigned warehouse.")
    password_hash = hash_password(body.new_password)
    await db.users.update_one(
        {"id": user["id"], "must_change_password": True},
        {"$set": {"password_hash": password_hash, "must_change_password": False,
                  "password_changed_at": now_iso()}},
    )
    user.update({"must_change_password": False, "password_hash": password_hash})
    if user["role"] == "supplier":
        user.setdefault("supplier_access_role", "branch_manager")
        user["branch_role"] = "Branch Manager"
    else:
        user.setdefault("store_access_role", "staff")
        user["branch_role"] = "Branch Manager" if user["store_access_role"] == "branch_manager" else "Staff"
        user["permissions"] = effective_store_permissions(user)
    token = create_token(user["id"], user)
    return {"token": token, "user": public_user_document(user)}


@api.get("/supplier/warehouses")
async def list_supplier_warehouses(user: dict = Depends(require_role("supplier"))):
    require_supplier_permission(user, "inventory")
    owner_id = supplier_owner_id(user)
    query = {"supplier_id": owner_id}
    if user.get("supplier_access_role") == "branch_manager":
        if not user.get("assigned_branch_id"):
            raise HTTPException(403, "A branch manager must be assigned to a warehouse.")
        query["id"] = user["assigned_branch_id"]
    warehouses = await db.supplier_warehouses.find(query, {"_id": 0}).sort("created_at", 1).to_list(500)
    warehouse_ids = [warehouse["id"] for warehouse in warehouses]
    inventory_rows = await db.warehouse_inventory.find(
        {"supplier_id": owner_id, "warehouse_id": {"$in": warehouse_ids}}, {"_id": 0},
    ).to_list(10000) if warehouse_ids else []
    product_ids = list({row["product_id"] for row in inventory_rows})
    products = await db.products.find(
        {"supplier_id": owner_id, "id": {"$in": product_ids}}, {"_id": 0, "id": 1, "name": 1},
    ).to_list(len(product_ids)) if product_ids else []
    product_names = {product["id"]: product.get("name", "") for product in products}
    by_warehouse = {}
    for row in inventory_rows:
        by_warehouse.setdefault(row["warehouse_id"], []).append({
            "product_id": row["product_id"], "name": product_names.get(row["product_id"], ""),
            "stock": int(row.get("stock", 0)),
            "reserved_stock": int(row.get("reserved_stock", 0) or 0),
            "available_stock": int(row.get("stock", 0) or 0) - int(row.get("reserved_stock", 0) or 0),
        })
    for warehouse in warehouses:
        warehouse["stock_items"] = by_warehouse.get(warehouse["id"], [])
    return warehouses


@api.post("/supplier/warehouses")
async def create_supplier_warehouse(
    body: SupplierWarehouseIn, user: dict = Depends(require_role("supplier")),
):
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can manage warehouses.")
    owner_id = supplier_owner_id(user)
    existing = await db.supplier_warehouses.find_one({
        "supplier_id": owner_id, "city_lower": body.city.casefold(),
    }, {"_id": 0, "id": 1})
    if existing:
        raise HTTPException(409, "A warehouse is already registered for this city.")
    warehouse_id = str(uuid.uuid4())
    now = now_iso()
    warehouse_coordinates = _saved_route_coordinates(body.model_dump())
    warehouse = {
        "id": warehouse_id, "supplier_id": owner_id, **body.model_dump(exclude_none=True),
        "servedCities": body.servedCities or [body.city],
        "city_lower": body.city.casefold(), "created_at": now, "updated_at": now,
    }
    if warehouse_coordinates:
        warehouse["route_coordinates"] = warehouse_coordinates
    if body.is_default:
        await db.supplier_warehouses.update_many(
            {"supplier_id": owner_id}, {"$set": {"is_default": False}},
        )
    await db.supplier_warehouses.insert_one(dict(warehouse))
    return warehouse


@api.put("/supplier/warehouses/{warehouse_id}")
async def update_supplier_warehouse(
    warehouse_id: str, body: SupplierWarehouseIn,
    user: dict = Depends(require_role("supplier")),
):
    if user.get("supplier_access_role") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can manage warehouses.")
    owner_id = supplier_owner_id(user)
    existing_warehouse = await db.supplier_warehouses.find_one(
        {"id": warehouse_id, "supplier_id": owner_id}, {"_id": 0, "city": 1, "address": 1},
    )
    if not existing_warehouse:
        raise HTTPException(404, "Warehouse not found.")
    duplicate = await db.supplier_warehouses.find_one({
        "supplier_id": owner_id, "city_lower": body.city.casefold(), "id": {"$ne": warehouse_id},
    }, {"_id": 0, "id": 1})
    if duplicate:
        raise HTTPException(409, "A warehouse is already registered for this city.")
    if body.is_default:
        await db.supplier_warehouses.update_many(
            {"supplier_id": owner_id}, {"$set": {"is_default": False}},
        )
    updated_fields = {
        **body.model_dump(exclude_none=True),
        "servedCities": body.servedCities or [body.city],
        "city_lower": body.city.casefold(),
        "updated_at": now_iso(),
    }
    warehouse_coordinates = _saved_route_coordinates(body.model_dump())
    invalidate_coordinates = not warehouse_coordinates and (
        body.address != (existing_warehouse.get("address") or "")
        or body.city != existing_warehouse.get("city")
    )
    if warehouse_coordinates:
        updated_fields["route_coordinates"] = warehouse_coordinates
    elif invalidate_coordinates:
        updated_fields.pop("lat", None)
        updated_fields.pop("lng", None)
    warehouse_update = {"$set": updated_fields}
    if invalidate_coordinates:
        warehouse_update["$unset"] = {"lat": "", "lng": "", "route_coordinates": ""}
    result = await db.supplier_warehouses.update_one(
        {"id": warehouse_id, "supplier_id": owner_id},
        warehouse_update,
    )
    if not result.matched_count:
        raise HTTPException(404, "Warehouse not found.")
    return await db.supplier_warehouses.find_one({"id": warehouse_id}, {"_id": 0})


async def _delete_supplier_warehouse(warehouse_id: str, user: dict):
    if user.get("supplier_access_role") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can manage warehouses.")
    owner_id = supplier_owner_id(user)
    warehouse = await db.supplier_warehouses.find_one(
        {"id": warehouse_id, "supplier_id": owner_id}, {"_id": 0, "id": 1},
    )
    if not warehouse:
        raise HTTPException(404, "Warehouse not found.")
    active_orders = await db.orders.count_documents({
        "supplier_id": owner_id, "warehouse_id": warehouse_id,
        "status": {"$in": ["Pending Payment", "Pending", "Processing", "In Transit"]},
    })
    if active_orders:
        raise HTTPException(409, "ფილიალს აქვს აქტიური შეკვეთები და ვერ წაიშლება.")
    debt, open_orders = await outstanding_debt({"supplier_id": owner_id, "warehouse_id": warehouse_id})
    if debt > 0:
        await log_financial_event(
            "warehouse_delete_blocked", user, "warehouse", warehouse_id,
            before={"debt": debt, "open_orders": open_orders},
        )
        raise HTTPException(
            409,
            f"საწყობის წაშლა შეუძლებელია, რადგან მასზე ფიქსირდება დავალიანება/ნისია (₾{debt:.2f}, "
            f"{open_orders} შეკვეთა). წაშლა დაშვებულია მხოლოდ დავალიანების სრულად დაფარვის შემდეგ.",
        )
    await log_financial_event("warehouse_deleted", user, "warehouse", warehouse_id, before={"debt": 0.0})
    async def delete(session):
        locked = await db.supplier_warehouses.update_one(
            {"id": warehouse_id, "supplier_id": owner_id},
            {"$inc": {"inventory_revision": 1}}, session=session,
        )
        if locked.matched_count != 1:
            raise HTTPException(404, "Warehouse not found.")
        active = await db.orders.count_documents({
            "supplier_id": owner_id, "warehouse_id": warehouse_id,
            "status": {"$in": ["Pending Payment", "Pending", "Processing", "In Transit"]},
        }, session=session)
        if active:
            raise HTTPException(409, "ფილიალს აქვს აქტიური შეკვეთები და ვერ წაიშლება.")
        pending = await db.warehouse_inventory.find_one({
            "supplier_id": owner_id, "warehouse_id": warehouse_id, "reserved_stock": {"$gt": 0},
        }, session=session)
        if pending:
            raise HTTPException(409, "Warehouse has pending inventory reservations.")
        await db.warehouse_inventory.delete_many({"supplier_id": owner_id, "warehouse_id": warehouse_id}, session=session)
        await db.products.update_many(
            {"supplier_id": owner_id, "warehouse_id": warehouse_id},
            {"$set": {"warehouse_id": None}}, session=session,
        )
        await db.supplier_warehouses.delete_one({"id": warehouse_id, "supplier_id": owner_id}, session=session)

    try:
        async with await client.start_session() as session:
            await session.with_transaction(delete)
    except PyMongoError as error:
        logger.exception("Could not confirm warehouse deletion for %s", warehouse_id)
        raise HTTPException(503, "Warehouse deletion could not be confirmed; retry.") from error
    return {"status": "deleted", "id": warehouse_id}


@api.delete("/supplier/warehouses/{warehouse_id}")
async def delete_supplier_warehouse(warehouse_id: str, user: dict = Depends(require_role("supplier"))):
    return await _delete_supplier_warehouse(warehouse_id, user)


@api.delete("/warehouses/{warehouse_id}")
async def delete_warehouse_alias(warehouse_id: str, user: dict = Depends(require_role("supplier"))):
    return await _delete_supplier_warehouse(warehouse_id, user)


@api.get("/supplier/warehouses/transfers")
async def list_warehouse_transfers(
    warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "transfers")
    owner_id = supplier_owner_id(user)
    query = {"supplier_id": owner_id}
    selected_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_id:
        query["$or"] = [{"from_warehouse_id": selected_id}, {"to_warehouse_id": selected_id}]
    return await db.warehouse_transfers.find(query, {"_id": 0}).sort("created_at", -1).to_list(200)


@api.post("/supplier/warehouses/transfers")
async def transfer_warehouse_stock(
    body: WarehouseTransferIn, user: dict = Depends(require_role("supplier")),
):
    if user.get("supplier_access_role") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can transfer stock between warehouses.")
    owner_id = supplier_owner_id(user)
    if body.from_warehouse_id == body.to_warehouse_id:
        raise HTTPException(422, "Choose two different warehouses.")
    warehouses = await db.supplier_warehouses.find({
        "supplier_id": owner_id, "id": {"$in": [body.from_warehouse_id, body.to_warehouse_id]},
        "active": True,
    }, {"_id": 0, "id": 1}).to_list(2)
    if {warehouse["id"] for warehouse in warehouses} != {body.from_warehouse_id, body.to_warehouse_id}:
        raise HTTPException(404, "Both transfer warehouses must exist and be active.")
    product = await db.products.find_one(
        {"id": body.product_id, "supplier_id": owner_id}, {"_id": 0, "id": 1, "name": 1},
    )
    if not product:
        raise HTTPException(404, "Product not found.")
    source = await db.warehouse_inventory.find_one({
        "supplier_id": owner_id, "product_id": body.product_id, "warehouse_id": body.from_warehouse_id,
    }, {"_id": 0})
    if not source or int(source.get("stock", 0)) - int(source.get("reserved_stock", 0) or 0) < body.quantity:
        raise HTTPException(409, "Insufficient stock at the source warehouse.")
    result = await db.warehouse_inventory.update_one(
        {"supplier_id": owner_id, "product_id": body.product_id, "warehouse_id": body.from_warehouse_id,
         "$expr": {"$gte": [
             {"$subtract": ["$stock", {"$ifNull": ["$reserved_stock", 0]}]}, body.quantity,
         ]}},
        {"$inc": {"stock": -body.quantity}, "$set": {"updated_at": now_iso()}},
    )
    if not result.modified_count:
        raise HTTPException(409, "Stock changed during transfer. Refresh and try again.")
    await db.warehouse_inventory.update_one(
        {"supplier_id": owner_id, "product_id": body.product_id, "warehouse_id": body.to_warehouse_id},
        {"$inc": {"stock": body.quantity}, "$set": {"updated_at": now_iso()},
         "$setOnInsert": {"id": str(uuid.uuid4()), "supplier_id": owner_id,
                          "product_id": body.product_id, "warehouse_id": body.to_warehouse_id}},
        upsert=True,
    )
    transfer = {
        "id": str(uuid.uuid4()), "supplier_id": owner_id, "product_id": body.product_id,
        "product_name": product.get("name", ""), "from_warehouse_id": body.from_warehouse_id,
        "to_warehouse_id": body.to_warehouse_id, "quantity": body.quantity,
        "note": body.note, "created_by": user["id"], "created_at": now_iso(),
    }
    await db.warehouse_transfers.insert_one(dict(transfer))
    return transfer


class CentralStockAssignIn(BaseModel):
    warehouse_id: str
    product_ids: Optional[List[str]] = None


@api.post("/supplier/warehouses/assign-central-stock")
async def assign_central_stock(
    body: CentralStockAssignIn, user: dict = Depends(require_role("supplier")),
):
    """Move products held in the central (warehouse-less) pool into a specific warehouse."""
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can assign stock to warehouses.")
    owner_id = supplier_owner_id(user)
    warehouse = await db.supplier_warehouses.find_one(
        {"id": body.warehouse_id, "supplier_id": owner_id, "active": True}, {"_id": 0, "id": 1},
    )
    if not warehouse:
        raise HTTPException(404, "Warehouse not found.")
    query = {"supplier_id": owner_id, "$or": [{"warehouse_id": None}, {"warehouse_id": {"$exists": False}}, {"warehouse_id": ""}]}
    if body.product_ids is not None:
        query["id"] = {"$in": body.product_ids}
    products = await db.products.find(query, {"_id": 0, "id": 1, "stock": 1, "reserved_stock": 1}).to_list(None)
    if any(int(product.get("reserved_stock", 0) or 0) for product in products):
        raise HTTPException(409, "Central stock with pending reservations cannot be moved.")
    assigned = 0
    for product in products:
        claimed = await db.products.update_one(
            {"id": product["id"], "supplier_id": owner_id, "$or": query["$or"],
             "reserved_stock": {"$in": [None, 0]}},
            {"$set": {"warehouse_id": body.warehouse_id}},
        )
        if not claimed.modified_count:
            continue
        await db.warehouse_inventory.update_one(
            {"supplier_id": owner_id, "product_id": product["id"], "warehouse_id": body.warehouse_id},
            {"$inc": {"stock": int(product.get("stock", 0) or 0)}, "$set": {"updated_at": now_iso()},
             "$setOnInsert": {"id": str(uuid.uuid4()), "supplier_id": owner_id,
                              "product_id": product["id"], "warehouse_id": body.warehouse_id}},
            upsert=True,
        )
        assigned += 1
    return {"status": "assigned", "warehouse_id": body.warehouse_id, "assigned_count": assigned}


@api.get("/supplier/staff")
async def list_supplier_staff(user: dict = Depends(require_role("supplier"))):
    if user.get("supplier_access_role") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can manage staff.")
    staff = await db.users.find(
        {"supplier_id": supplier_owner_id(user), "supplier_access_role": "branch_manager"},
        {"_id": 0, "password_hash": 0},
    ).sort("created_at", -1).to_list(500)
    for member in staff:
        operational = set(member.get("operational_permissions", []))
        member["branch_id"] = member.get("assigned_branch_id", "")
        member["permissions"] = {
            "orders": "orders" in operational,
            "inventory": "inventory" in operational,
            "transfers": "transfers" in operational,
            "deliveries": bool(operational.intersection({"drivers", "routes", "deliveries"})),
        }
    return staff


@api.post("/supplier/staff")
async def create_supplier_staff(
    body: SupplierStaffIn, user: dict = Depends(require_role("supplier")),
):
    if user.get("supplier_access_role") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can manage staff.")
    owner_id = supplier_owner_id(user)
    email = body.email.lower()
    if await db.users.find_one({"email": email}, {"_id": 0, "id": 1}):
        raise HTTPException(409, "An account with this email already exists.")
    warehouse = await db.supplier_warehouses.find_one(
        {"id": body.branch_id, "supplier_id": owner_id, "active": True}, {"_id": 0, "id": 1},
    )
    if not warehouse:
        raise HTTPException(404, "Assigned warehouse not found or inactive.")
    temporary_password = secrets.token_urlsafe(12)
    staff = {
        "id": str(uuid.uuid4()), "email": email, "password_hash": hash_password(temporary_password),
        "name": body.name, "business_name": body.name, "role": "supplier",
        "supplier_id": owner_id, "supplier_access_role": "branch_manager",
        "assigned_branch_id": body.branch_id, "branch_id": body.branch_id,
        "operational_permissions": body.resolved_permissions(),
        "permissions": body.permissions or {},
        "phone": body.phone, "active": body.active,
        "must_change_password": True, "email_verified": False, "status": "active",
        "created_at": now_iso(),
    }
    await db.users.insert_one(dict(staff))
    await _ensure_admin_contacts(staff["id"])
    delivered = await try_send_email(
        to=email,
        subject="Distro Logistics branch manager invitation",
        html=(
            f"<p>Hello {html_escape(body.name)},</p>"
            "<p>Your distributor branch manager account is ready. Sign in with your email and the "
            f"temporary password below. You will be required to change it at first sign-in.</p>"
            f"<p><strong>Temporary password:</strong> {html_escape(temporary_password)}</p>"
        ),
    )
    staff.pop("password_hash", None)
    staff["invitation_email_sent"] = delivered
    staff["temporary_password"] = temporary_password
    return staff


@api.put("/supplier/staff/{staff_id}")
async def update_supplier_staff(
    staff_id: str, body: SupplierStaffIn, user: dict = Depends(require_role("supplier")),
):
    if user.get("supplier_access_role") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can manage staff.")
    owner_id = supplier_owner_id(user)
    warehouse = await db.supplier_warehouses.find_one(
        {"id": body.branch_id, "supplier_id": owner_id, "active": True}, {"_id": 0, "id": 1},
    )
    if not warehouse:
        raise HTTPException(404, "Assigned warehouse not found or inactive.")
    existing = await db.users.find_one(
        {"id": staff_id, "supplier_id": owner_id, "supplier_access_role": "branch_manager"},
        {"_id": 0, "id": 1},
    )
    if not existing:
        raise HTTPException(404, "Staff member not found.")
    duplicate = await db.users.find_one({"email": body.email.lower(), "id": {"$ne": staff_id}}, {"_id": 0, "id": 1})
    if duplicate:
        raise HTTPException(409, "An account with this email already exists.")
    await db.users.update_one({"id": staff_id}, {"$set": {
        "name": body.name, "business_name": body.name, "email": body.email.lower(),
        "assigned_branch_id": body.branch_id, "branch_id": body.branch_id,
        "operational_permissions": body.resolved_permissions(),
        "permissions": body.permissions or {},
        "phone": body.phone, "active": body.active,
        "updated_at": now_iso(),
    }})
    staff = await db.users.find_one({"id": staff_id}, {"_id": 0})
    return public_user_document(staff)


@api.post("/forgot-password")
async def forgot_password(body: ForgotPasswordIn):
    email = str(body.email).strip().lower()
    user = await db.users.find_one({"email": email}, {"_id": 0, "id": 1, "email": 1, "name": 1})
    if user:
        now = datetime.now(timezone.utc)
        recent_reset = await db.password_resets.find_one({
            "email": email, "created_at": {"$gt": now - timedelta(seconds=60)},
        })
        if not recent_reset:
            code = f"{secrets.randbelow(1_000_000):06d}"
            code_hash = hash_otp(code)
            await db.password_resets.delete_many({"email": email})
            await db.password_resets.insert_one({
                "user_id": user["id"], "email": email, "code_hash": code_hash,
                "expires_at": now + timedelta(minutes=10), "created_at": now, "attempts": 0,
            })
            app_env = os.getenv("APP_ENV", "").casefold()
            debug_reset_code = os.getenv("PASSWORD_RESET_DEBUG", "").casefold() in {"1", "true", "yes"}
            if app_env in {"development", "dev", "test", "testing"} or debug_reset_code:
                print(f"[password-reset test code] {email}: {code}", flush=True)
            sent = await try_send_email(
                to=user["email"], subject="Your Distro Logistics password reset code",
                html=password_reset_otp_email_html(code, user.get("name", "")),
            )
            if not sent:
                await db.password_resets.delete_one({"email": email, "code_hash": code_hash})
    return {"message": "If an account exists for that email, a password reset code has been sent."}


@api.post("/reset-password")
async def reset_password(body: ResetPasswordIn):
    email = str(body.email).strip().lower()
    now = datetime.now(timezone.utc)
    reset = await db.password_resets.find_one({"email": email})
    expires_at = reset.get("expires_at") if reset else None
    if expires_at is not None:
        expires_at = expires_at.replace(tzinfo=timezone.utc) if expires_at.tzinfo is None else expires_at.astimezone(timezone.utc)
    if not reset or expires_at <= now or reset.get("attempts", 0) >= 5:
        if reset:
            await db.password_resets.delete_one({"email": email})
        raise HTTPException(400, "This password reset code is invalid or has expired.")
    if not secrets.compare_digest(hash_otp(body.code), reset["code_hash"]):
        if reset.get("attempts", 0) + 1 >= 5:
            await db.password_resets.delete_one({"email": email, "code_hash": reset["code_hash"]})
        else:
            await db.password_resets.update_one(
                {"email": email, "code_hash": reset["code_hash"], "expires_at": {"$gt": now}},
                {"$inc": {"attempts": 1}},
            )
        raise HTTPException(400, "This password reset code is invalid or has expired.")
    consumed = await db.password_resets.find_one_and_delete({
        "email": email, "code_hash": reset["code_hash"],
        "expires_at": {"$gt": now}, "attempts": {"$lt": 5},
    })
    if not consumed:
        raise HTTPException(400, "This password reset code is invalid or has expired.")
    result = await db.users.update_one(
        {"id": consumed["user_id"]},
        {"$set": {"password_hash": hash_password(body.password)}},
    )
    if result.matched_count == 0:
        raise HTTPException(400, "This password reset code is invalid or has expired.")
    await db.password_resets.delete_many({"email": email})
    return {"message": "Password reset successfully. You can now sign in."}

@api.get("/auth/me")
async def me(user: dict = Depends(get_current_user)):
    if user.get("role") == "retailer":
        # Backfills accounts created before entityGroup existed (and staff inherit the owner's type).
        group = user.get("entityGroup")
        if group not in ("RETAIL", "SERVICE"):
            group = _entity_group_for_type(await _entity_type_for_user(user))
        user = {**user, "entityGroup": group, "is_retail": group == "RETAIL"}
    elif user.get("role") == "supplier":
        owner_id = supplier_owner_id(user)
        owner = user if owner_id == user.get("id") else await db.users.find_one(
            {"id": owner_id, "role": "supplier"}, {"_id": 0, "status": 1},
        )
        if not owner:
            raise HTTPException(403, "The business account is not active.")
        user = {**user, "supplier_account_status": owner.get("status", "active")}
    return {k: v for k, v in user.items() if k not in ADMIN_ONLY_USER_FIELDS | {"payment_cards", "card_token"}}


# ---------- products ----------
async def _apply_regional_product_stock(products: List[dict], city: Optional[str] = None,
                                        warehouse_id: Optional[str] = None,
                                        fallback_address: Optional[str] = None,
                                        include_missing: bool = False,
                                        available_stock: bool = True) -> List[dict]:
    if not products:
        return products
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    inventory_collection = getattr(db, "warehouse_inventory", None)
    if warehouse_collection is None:
        requested_city = _canon_city(city).casefold()
        city_filtered = bool(requested_city and requested_city not in ALL_CITY_TOKENS)
        if city_filtered or warehouse_id and warehouse_id not in {"all", ""}:
            for product in products:
                product["warehouse_id"] = None
                product["stock"] = 0
        return products
    supplier_ids = list({product.get("supplier_id") for product in products if product.get("supplier_id")})
    warehouses = await warehouse_collection.find(
        {"supplier_id": {"$in": supplier_ids}, "active": True}, {"_id": 0},
    ).sort("is_default", -1).to_list(3000)
    warehouses_by_supplier = {}
    for warehouse in warehouses:
        warehouses_by_supplier.setdefault(warehouse.get("supplier_id"), []).append(warehouse)
    requested_city = _canon_city(city).casefold()
    city_filtered = bool(requested_city and requested_city not in ALL_CITY_TOKENS)
    routed_by_supplier = {}
    if warehouse_id and warehouse_id not in {"all", ""}:
        routed_by_supplier = {
            supplier_id: warehouse_id for supplier_id in supplier_ids
            if any(
                warehouse.get("id") == warehouse_id
                for warehouse in warehouses_by_supplier.get(supplier_id, [])
            )
        }
    elif city_filtered:
        for supplier_id in supplier_ids:
            selected = next(
                (warehouse for warehouse in warehouses_by_supplier.get(supplier_id, [])
                 if _warehouse_serves_city(warehouse, city)),
                None,
            )
            if selected:
                routed_by_supplier[supplier_id] = selected["id"]
    elif fallback_address:
        for supplier_id in supplier_ids:
            routed = await _warehouse_for_supplier_location(supplier_id, fallback_address)
            if routed:
                routed_by_supplier[supplier_id] = routed

    selected_warehouse_ids = set(routed_by_supplier.values())
    product_ids = [product["id"] for product in products if product.get("id")]
    stock_query = {
        "supplier_id": {"$in": supplier_ids},
        "product_id": {"$in": product_ids},
    }
    if selected_warehouse_ids:
        stock_query["warehouse_id"] = {"$in": list(selected_warehouse_ids)}
    elif city_filtered or warehouse_id and warehouse_id not in {"all", ""}:
        stock_query["warehouse_id"] = {"$in": []}
    stock_rows = (
        await inventory_collection.find(stock_query, {"_id": 0}).to_list(10000)
        if product_ids and inventory_collection is not None else []
    )
    stock_by_product = {}
    for stock in stock_rows:
        supplier_id = stock.get("supplier_id")
        selected_id = routed_by_supplier.get(supplier_id)
        if selected_id:
            if stock.get("warehouse_id") != selected_id:
                continue
            quantity = stock.get("stock")
            reserved = int(stock.get("reserved_stock", 0) or 0)
            stock_by_product[stock["product_id"]] = (
                int(quantity) if quantity is not None else None, reserved, stock.get("warehouse_id"),
            )
        else:
            current, reserved, _warehouse = stock_by_product.get(stock["product_id"], (0, 0, None))
            quantity = stock.get("stock")
            stock_by_product[stock["product_id"]] = (
                current + int(quantity) if current is not None and quantity is not None else None,
                reserved + int(stock.get("reserved_stock", 0) or 0), None,
            )
    for product in products:
        routed = routed_by_supplier.get(product.get("supplier_id"))
        if routed:
            regional_stock = stock_by_product.get(product.get("id"))
            if regional_stock:
                product["warehouse_id"] = routed
                product["physical_stock"], product["reserved_stock"], _ = regional_stock
                product["available_stock"] = (
                    product["physical_stock"] - product["reserved_stock"]
                    if product["physical_stock"] is not None else None
                )
                product["stock"] = product["available_stock"] if available_stock else product["physical_stock"]
            else:
                product["warehouse_id"] = routed if include_missing else None
                product["stock"] = None if include_missing else 0
            continue
        if product.get("id") in stock_by_product:
            product["physical_stock"], product["reserved_stock"], product["warehouse_id"] = stock_by_product[product["id"]]
            product["available_stock"] = (
                product["physical_stock"] - product["reserved_stock"]
                if product["physical_stock"] is not None else None
            )
            product["stock"] = product["available_stock"] if available_stock else product["physical_stock"]
        else:
            product["warehouse_id"] = None
            if city_filtered or warehouse_id and warehouse_id not in {"all", ""} or fallback_address:
                product["stock"] = None if include_missing else 0
            elif product.get("stock") is not None:
                product["physical_stock"] = int(product["stock"])
                product["reserved_stock"] = int(product.get("reserved_stock", 0) or 0)
                product["available_stock"] = product["physical_stock"] - product["reserved_stock"]
                if available_stock:
                    product["stock"] = product["available_stock"]
    return products


def _warehouse_served_cities(warehouse: dict) -> List[str]:
    cities = warehouse.get("servedCities")
    if not isinstance(cities, list):
        return []
    return [_canon_city(city).casefold() for city in cities if city]


def _warehouse_serves_city(warehouse: dict, city: Optional[str]) -> bool:
    normalized_city = _canon_city(city).casefold()
    return bool(normalized_city and normalized_city in _warehouse_served_cities(warehouse))


async def _regional_warehouses_by_supplier(supplier_ids: List[str], city: str) -> dict:
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    if warehouse_collection is None or not supplier_ids:
        return {}
    warehouses = await warehouse_collection.find(
        {"supplier_id": {"$in": supplier_ids}, "active": True}, {"_id": 0},
    ).sort("is_default", -1).to_list(3000)
    result = {}
    for warehouse in warehouses:
        supplier_id = warehouse.get("supplier_id")
        if supplier_id and supplier_id not in result and _warehouse_serves_city(warehouse, city):
            result[supplier_id] = warehouse.get("id")
    return {supplier_id: warehouse_id for supplier_id, warehouse_id in result.items() if warehouse_id}


def _saved_route_coordinates(location: Optional[dict]) -> Optional[dict]:
    location = location or {}
    coordinates = location.get("route_coordinates") if isinstance(location.get("route_coordinates"), dict) else location
    lat = coordinates.get("lat")
    lng = coordinates.get("lng", coordinates.get("lon"))
    if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
        return None
    if not math.isfinite(lat) or not math.isfinite(lng) or not -90 <= lat <= 90 or not -180 <= lng <= 180:
        return None
    return {"lat": float(lat), "lon": float(lng)}


async def _store_branch_delivery_location(user: dict, branch_id: str) -> tuple[str, dict, Optional[str]]:
    owner_id = store_owner_id(user)
    branch = await db.store_branches.find_one(
        {"id": branch_id, "retailer_id": owner_id, "active": True}, {"_id": 0},
    )
    if not branch and branch_id == owner_id:
        branch = await db.users.find_one({"id": owner_id}, {"_id": 0}) or user
    coordinates = _saved_route_coordinates(branch)
    if not coordinates:
        raise HTTPException(409, "Pin this delivery address on the map before placing an order.")
    address = (branch.get("address") or user.get("address") or "").strip()
    if not address:
        raise HTTPException(409, "Add a street address to the selected map pin before ordering.")
    city = branch.get("city") or user.get("city") or ""
    if city and city.casefold() not in address.casefold():
        address = f"{address}, {city}"
    return address, coordinates, city or None


async def _store_routing_address(user: dict, branch_id: Optional[str], delivery_address: str) -> str:
    owner_id = store_owner_id(user)
    if branch_id:
        branch = await db.store_branches.find_one({"id": branch_id, "retailer_id": owner_id}, {"_id": 0, "address": 1, "city": 1})
        if branch and branch.get("address"):
            address = branch["address"].strip()
            city = (branch.get("city") or "").strip()
            return address if not city or city.casefold() in address.casefold() else f"{address} {city}"
    if user.get("city"):
        return f"{delivery_address} {user['city']}"
    return delivery_address


async def _store_city(user: dict, branch_id: Optional[str] = None) -> Optional[str]:
    owner_id = store_owner_id(user)
    if branch_id:
        branch = await db.store_branches.find_one(
            {"id": branch_id, "retailer_id": owner_id}, {"_id": 0, "city": 1},
        )
        if branch and branch.get("city"):
            return _canon_city(branch["city"])
    city = user.get("city")
    if not city and owner_id != user.get("id"):
        owner = await db.users.find_one({"id": owner_id}, {"_id": 0, "city": 1})
        city = (owner or {}).get("city")
    return _canon_city(city) if city else None


async def _warehouse_for_supplier_location(
    supplier_id: str, address: str, city: Optional[str] = None,
) -> Optional[str]:
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    if warehouse_collection is None:
        return None
    warehouses = await warehouse_collection.find(
        {"supplier_id": supplier_id, "active": True}, {"_id": 0},
    ).sort("is_default", -1).to_list(500)
    if city:
        matching = [warehouse for warehouse in warehouses if _warehouse_serves_city(warehouse, city)]
        return matching[0]["id"] if matching else None
    normalized_address = " ".join(str(address or "").split()).casefold()
    matching_warehouses = []
    for warehouse in warehouses:
        raw_cities = warehouse.get("servedCities")
        if not isinstance(raw_cities, list) or not raw_cities:
            raw_cities = [warehouse.get("city")]
        city_names = {
            " ".join(str(value or "").split()).casefold()
            for raw_city in raw_cities if raw_city
            for value in (raw_city, _canon_city(raw_city))
        }
        for city_name in city_names:
            if city_name and city_name in normalized_address:
                matching_warehouses.append((len(city_name), warehouse))
    if matching_warehouses:
        return max(matching_warehouses, key=lambda match: match[0])[1]["id"]
    return next((warehouse["id"] for warehouse in warehouses if warehouse.get("is_default")), None) or (
        warehouses[0]["id"] if warehouses else None
    )


async def reserve_product_stock(
    supplier_id: str, product_id: str, warehouse_id: Optional[str], quantity: int, session=None,
) -> bool:
    available = {"$gte": [{"$subtract": ["$stock", {"$ifNull": ["$reserved_stock", 0]}]}, quantity]}
    inventory = getattr(db, "warehouse_inventory", None)
    if inventory is not None and warehouse_id:
        result = await inventory.update_one(
            {"supplier_id": supplier_id, "product_id": product_id, "warehouse_id": warehouse_id,
             "$expr": available},
            {"$inc": {"stock": -quantity}, "$set": {"updated_at": now_iso()}},
            **({"session": session} if session is not None else {}),
        )
        if result.modified_count:
            return True
        return False
    result = await db.products.update_one(
        {"id": product_id, "supplier_id": supplier_id, "$expr": available},
        {"$inc": {"stock": -quantity}},
        **({"session": session} if session is not None else {}),
    )
    return bool(result.modified_count)


async def available_product_stock(supplier_id: str, product_id: str, warehouse_id: Optional[str], fallback: int) -> int:
    inventory = getattr(db, "warehouse_inventory", None)
    if inventory is not None and warehouse_id:
        stock = await inventory.find_one(
            {"supplier_id": supplier_id, "product_id": product_id, "warehouse_id": warehouse_id},
            {"_id": 0, "stock": 1, "reserved_stock": 1},
        )
        if stock:
            return int(stock.get("stock", 0) or 0) - int(stock.get("reserved_stock", 0) or 0)
        return 0
    product = await db.products.find_one(
        {"id": product_id, "supplier_id": supplier_id}, {"_id": 0, "stock": 1, "reserved_stock": 1},
    )
    if product:
        return int(product.get("stock", 0) or 0) - int(product.get("reserved_stock", 0) or 0)
    return int(fallback or 0)


def _inventory_target(supplier_id, product_id, warehouse_id):
    if warehouse_id:
        return db.warehouse_inventory, {
            "supplier_id": supplier_id, "product_id": product_id, "warehouse_id": warehouse_id,
        }
    return db.products, {"id": product_id, "supplier_id": supplier_id}


async def set_physical_stock(supplier_id, product_id, warehouse_id, quantity, session=None):
    collection, key = _inventory_target(supplier_id, product_id, warehouse_id)
    options = {"session": session} if session is not None else {}
    if warehouse_id:
        await collection.update_one(
            key, {"$setOnInsert": {"id": str(uuid.uuid4()), **key, "stock": 0}},
            upsert=True, **options,
        )
    result = await collection.update_one(
        {**key, "$or": [{"reserved_stock": {"$exists": False}}, {"reserved_stock": {"$lte": quantity}}]},
        {"$set": {"stock": quantity, "updated_at": now_iso()}}, **options,
    )
    if result.matched_count != 1:
        raise HTTPException(409, "Physical stock cannot be lower than reserved stock.")


async def reserve_order_inventory(lines, session):
    for line in lines:
        quantity = int(line["quantity"])
        if quantity <= 0:
            raise HTTPException(400, "Order quantity must be positive.")
        product = await db.products.update_one(
            {"id": line["product_id"], "supplier_id": line["supplier_id"]},
            {"$inc": {"inventory_revision": 1}}, session=session,
        )
        if product.matched_count != 1:
            raise HTTPException(409, "The ordered product is no longer available.")
        if line.get("warehouse_id"):
            warehouse = await db.supplier_warehouses.update_one(
                {"id": line["warehouse_id"], "supplier_id": line["supplier_id"], "active": True},
                {"$inc": {"inventory_revision": 1}}, session=session,
            )
            if warehouse.matched_count != 1:
                raise HTTPException(409, "The selected warehouse is no longer available.")
        collection, key = _inventory_target(line["supplier_id"], line["product_id"], line.get("warehouse_id"))
        result = await collection.update_one({
            **key,
            "$expr": {"$gte": [{"$subtract": ["$stock", {"$ifNull": ["$reserved_stock", 0]}]}, quantity]},
        }, {"$inc": {"reserved_stock": quantity}}, session=session)
        if result.modified_count != 1:
            raise HTTPException(409, "Stock changed. Refresh availability and try again.")


async def finish_order_inventory(order, consume, session):
    for item in order.get("items", []):
        quantity = int(item["quantity"])
        collection, key = _inventory_target(order["supplier_id"], item["product_id"], order.get("warehouse_id"))
        increments = {"reserved_stock": -quantity}
        query = {**key, "reserved_stock": {"$gte": quantity}}
        if consume:
            increments["stock"] = -quantity
            query["stock"] = {"$gte": quantity}
        result = await collection.update_one(query, {"$inc": increments}, session=session)
        if result.modified_count != 1:
            raise HTTPException(409, "Order inventory reservation is inconsistent; contact support.")
    if consume and order.get("items"):
        await db.inventory_movements.insert_many([{
            "id": str(uuid.uuid4()), "type": "sale", "sale_source": "app",
            "reference": order.get("checkout_id", order["id"]),
            "supplier_id": order["supplier_id"], "product_id": item["product_id"],
            "warehouse_id": order.get("warehouse_id"), "quantity": -int(item["quantity"]),
            "created_at": now_iso(),
        } for item in order["items"]], session=session)


async def release_product_stock(supplier_id: str, product_id: str, warehouse_id: Optional[str], quantity: int) -> None:
    inventory = getattr(db, "warehouse_inventory", None)
    if inventory is not None and warehouse_id:
        result = await inventory.update_one(
            {"supplier_id": supplier_id, "product_id": product_id, "warehouse_id": warehouse_id},
            {"$inc": {"stock": quantity}, "$set": {"updated_at": now_iso()}},
        )
        if result.modified_count:
            return
        return
    await db.products.update_one(
        {"id": product_id, "supplier_id": supplier_id}, {"$inc": {"stock": quantity}},
    )


SALE_SOURCES = ("app", "external")


async def deduct_inventory(
    lines: list, sale_source: str = "app", reference: str = "",
    out_of_stock_detail: str = "Insufficient stock. Refresh availability and try again.",
    session=None,
) -> list:
    """Central stock deduction shared by app checkouts and external sales sync.

    Each line is {supplier_id, product_id, warehouse_id, quantity}. Deduction is atomic per line;
    if any line fails, every line already deducted is restored and a 409 is raised.
    """
    if sale_source not in SALE_SOURCES:
        raise ValueError("Unknown sale source.")
    deducted = []
    for line in lines:
        ok = await reserve_product_stock(
            line["supplier_id"], line["product_id"], line.get("warehouse_id"), line["quantity"],
            **({"session": session} if session is not None else {}),
        )
        if not ok:
            if session is None:
                await restore_inventory(deducted)
            raise HTTPException(409, out_of_stock_detail)
        deducted.append({
            "supplier_id": line["supplier_id"], "product_id": line["product_id"],
            "warehouse_id": line.get("warehouse_id"), "quantity": line["quantity"],
        })
    movements = getattr(db, "inventory_movements", None)
    if movements is not None and deducted:
        await movements.insert_many([{
            "id": str(uuid.uuid4()), "type": "sale", "sale_source": sale_source, "reference": reference,
            "supplier_id": d["supplier_id"], "product_id": d["product_id"],
            "warehouse_id": d["warehouse_id"], "quantity": -d["quantity"], "created_at": now_iso(),
        } for d in deducted], **({"session": session} if session is not None else {}))
    return deducted


async def restore_inventory(lines: list) -> None:
    for line in lines:
        await release_product_stock(
            line["supplier_id"], line["product_id"], line.get("warehouse_id"), line["quantity"],
        )


async def _supplier_logo_map(supplier_ids) -> dict:
    """Map supplier id -> logo_url (None when no logo uploaded) in a single query."""
    ids = list({sid for sid in supplier_ids if sid})
    users = getattr(db, "users", None)
    if not ids or users is None:
        return {}
    rows = await users.find({"id": {"$in": ids}}, {"_id": 0, "id": 1, "logo_url": 1}).to_list(len(ids))
    return {u["id"]: u.get("logo_url") or None for u in rows}


async def _attach_supplier_logos(docs: List[dict]) -> List[dict]:
    logos_by_id = await _supplier_logo_map(d.get("supplier_id") for d in docs)
    for d in docs:
        d["supplier_logo"] = logos_by_id.get(d.get("supplier_id"))
    return docs


@api.get("/products")
async def list_products(category: Optional[str] = None, supplier_id: Optional[str] = None,
                        search: Optional[str] = None, availability: Optional[str] = None,
                        city: Optional[str] = None, cities: Optional[str] = None,
                        warehouse_id: Optional[str] = None, branch_id: Optional[str] = None,
                        user: Optional[dict] = Depends(get_current_user)):
    selected_warehouse_id = None
    if user and user.get("role") == "supplier":
        require_supplier_permission(user, "inventory")
        supplier_id = supplier_owner_id(user)
        selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    elif user and user.get("role") != "retailer":
        selected_warehouse_id = warehouse_id
    is_retailer = bool(user and user.get("role") == "retailer")
    serving_ids = None
    retailer_city = await _retailer_city(user)
    if is_retailer and branch_id:
        retailer_city = await _store_city(user, await resolve_store_branch(user, branch_id))
    city_filter = [retailer_city] if retailer_city else _parse_city_filter(city, cities)
    if is_retailer and city_filter:
        city_filter = city_filter[:1]
    city = city_filter[0] if len(city_filter) == 1 else None
    if is_retailer and not city:
        return []
    regional_warehouse_ids = None
    if user and user.get("role") == "retailer":
        entity_type = await _entity_type_for_user(user)
        if entity_type:
            serving_ids = await _serving_supplier_ids(entity_type)
    if supplier_id and user and user.get("role") == "retailer":
        entity_type = await _entity_type_for_user(user)
        if entity_type:
            supplier = await db.users.find_one(
                {"id": supplier_id, "role": "supplier"},
                {"_id": 0, "business_sectors": 1, "servedSectors": 1},
            )
            if not supplier or not _supplier_serves_entity(supplier, entity_type):
                return []
    q = {}
    if category and category not in ("All Products", "all"):
        q["category"] = category
    if city_filter:
        suppliers = await db.users.find({"role": "supplier"}, {"_id": 0, "id": 1, "city": 1, "cities": 1}).to_list(1000)
        if is_retailer:
            regional_warehouse_ids = await _regional_warehouses_by_supplier(
                [supplier["id"] for supplier in suppliers], city,
            )
            matching_supplier_ids = list(regional_warehouse_ids)
        else:
            warehouse_collection = getattr(db, "supplier_warehouses", None)
            warehouses = await warehouse_collection.find(
                {"active": True}, {"_id": 0, "supplier_id": 1, "city": 1, "servedCities": 1},
            ).to_list(3000) if warehouse_collection is not None else []
            warehouse_supplier_ids = {
                warehouse["supplier_id"] for warehouse in warehouses
                if warehouse.get("supplier_id") and any(
                    _warehouse_serves_city(warehouse, requested_city) for requested_city in city_filter
                )
            }
            matching_supplier_ids = [
                supplier["id"] for supplier in suppliers
                if _supplier_serves_any_city(supplier, city_filter) or supplier["id"] in warehouse_supplier_ids
            ]
        if supplier_id:
            if supplier_id not in matching_supplier_ids:
                return []
            q["supplier_id"] = supplier_id
        else:
            if not matching_supplier_ids:
                return []
            q["supplier_id"] = {"$in": matching_supplier_ids}
    elif supplier_id:
        q["supplier_id"] = supplier_id
    if serving_ids is not None:
        current = q.get("supplier_id")
        if isinstance(current, dict):
            serving_ids = [sid for sid in serving_ids if sid in current["$in"]]
        elif current:
            serving_ids = [sid for sid in serving_ids if sid == current]
        if not serving_ids:
            return []
        q["supplier_id"] = {"$in": serving_ids}
    if search and search.strip():
        search_pattern = re.escape(search.strip())
        q["$or"] = [
            {"name": {"$regex": search_pattern, "$options": "i"}},
            {"supplier_name": {"$regex": search_pattern, "$options": "i"}},
        ]
    docs = await db.products.find(q, {"_id": 0}).to_list(500)
    for product in docs:
        if not str(product.get("category") or "").strip():
            product["category"] = classify_product_category(product.get("name", "")) or "Other"
    is_supplier = bool(user and user.get("role") == "supplier")
    docs = await _apply_regional_product_stock(
        docs, city if not is_supplier else None, selected_warehouse_id,
        (user or {}).get("city") if is_retailer else None, include_missing=is_retailer,
        available_stock=not is_supplier,
    )
    if regional_warehouse_ids is not None:
        docs = [
            product for product in docs
            if product.get("supplier_id") in regional_warehouse_ids
            and product.get("warehouse_id") == regional_warehouse_ids[product["supplier_id"]]
        ]
    if user and user.get("role") == "supplier" and selected_warehouse_id:
        scoped_products = await db.warehouse_inventory.find(
            {"supplier_id": supplier_owner_id(user), "warehouse_id": selected_warehouse_id},
            {"_id": 0, "product_id": 1},
        ).to_list(10000)
        allowed_product_ids = {stock["product_id"] for stock in scoped_products}
        docs = [product for product in docs if product["id"] in allowed_product_ids]
    if availability == "in_stock":
        docs = [product for product in docs if int(product.get("stock", 0) or 0) > 0]
    if user and user.get("role") == "retailer" and docs:
        allowed_categories = await _allowed_categories_for_user(user)
        docs = [p for p in docs if _category_allowed(p.get("category", "Other"), allowed_categories)]
    if not is_supplier and docs:
        declared_by_supplier = await _declared_category_names(list({p.get("supplier_id") for p in docs if p.get("supplier_id")}))
        docs = [
            p for p in docs
            if p.get("supplier_id") not in declared_by_supplier
            or p.get("category", "Other") in declared_by_supplier[p["supplier_id"]]
        ]
    if user and user.get("role") == "retailer":
        docs = await _apply_partner_pricing(docs, store_owner_id(user))
        docs.sort(key=lambda p: not p.get("is_promo"))  # stable: promos first
    for product in docs:
        product.pop("applied_return_ids", None)
    return await _attach_supplier_logos(docs)


# ---------- Private B2B partner connections & custom pricing ----------
CONNECTION_STATUSES = ("PENDING", "APPROVED", "REJECTED")


class ConnectionRequestIn(BaseModel):
    distributor_id: str = Field(min_length=1)


class ConnectionInviteIn(BaseModel):
    store_id: str = Field(min_length=1)


class ConnectionInvitationResponseIn(BaseModel):
    connection_id: str = Field(min_length=1)
    status: str

    @field_validator("status")
    @classmethod
    def validate_status(cls, value):
        value = (value or "").upper()
        if value not in {"APPROVED", "REJECTED"}:
            raise ValueError("status must be APPROVED or REJECTED")
        return value


async def log_connection_event(connection: dict, actor: dict, action: str,
                               previous_status: Optional[str], next_status: Optional[str]) -> None:
    await connection_audit_logs.insert_one({
        "id": str(uuid.uuid4()), "connection_id": connection.get("id"),
        "store_id": connection.get("store_id"), "distributor_id": connection.get("distributor_id"),
        "action": action, "previous_status": previous_status, "next_status": next_status,
        "actor_id": actor.get("id"), "actor_role": actor.get("role"), "at": now_iso(),
    })


class CustomPriceIn(BaseModel):
    product_id: str = Field(min_length=1)
    custom_price: float = Field(ge=0)


class ConnectionApproveIn(BaseModel):
    store_id: str = Field(min_length=1)
    status: str = "APPROVED"
    discount_percent: Optional[float] = Field(default=None, ge=0, le=100)
    custom_prices: List[CustomPriceIn] = []

    @field_validator("status")
    @classmethod
    def _valid_status(cls, v):
        v = (v or "").upper()
        if v not in ("APPROVED", "REJECTED"):
            raise ValueError("status must be APPROVED or REJECTED")
        return v


def _locked_product(product: dict) -> dict:
    product["price"] = None
    product["price_per_unit"] = None
    product["tier_pricing"] = []
    product["isLocked"] = True
    return product


def _offer_history_event(offer: dict, action: str, actor: Optional[dict], at: str) -> dict:
    return {
        "id": str(uuid.uuid4()), "offer_id": offer.get("id"),
        "distributor_id": offer.get("distributor_id"), "store_id": offer.get("store_id"),
        "product_id": offer.get("product_id"), "offer_price": offer.get("offer_price"),
        "created_at": offer.get("created_at"), "expiresAt": offer.get("expiresAt"),
        "action": action, "actor_id": (actor or {}).get("id"),
        "actor_role": (actor or {}).get("role"), "at": at,
    }


async def _expire_product_offers(
    distributor_id: Optional[str] = None,
    store_id: Optional[str] = None,
    distributor_ids: Optional[List[str]] = None,
) -> None:
    offers = getattr(db, "product_offers", None)
    history = getattr(db, "product_offer_history", None)
    if offers is None:
        return
    now = datetime.now(timezone.utc).isoformat()
    query = {"status": "active", "expiresAt": {"$lte": now}}
    if distributor_id:
        query["distributor_id"] = distributor_id
    elif distributor_ids is not None:
        query["distributor_id"] = {"$in": distributor_ids}
    if store_id:
        query["store_id"] = store_id
    expired = await offers.find(query, {"_id": 0}).to_list(5000)
    for offer in expired:
        result = await offers.update_one(
            {"id": offer["id"], "status": "active"},
            {"$set": {"status": "expired", "updated_at": now}},
        )
        if result.modified_count and history is not None:
            await history.insert_one(_offer_history_event(offer, "expired", None, now))


def _promo_ts(value: datetime) -> str:
    # Fixed-width UTC format so lexicographic comparison equals chronological comparison.
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


async def expire_product_promotions(distributor_ids: Optional[List[str]] = None) -> int:
    """Close promotions whose end time has passed; prices/positions revert because nothing else was mutated."""
    query = {"status": {"$in": ["scheduled", "active"]}, "ends_at": {"$lte": _promo_ts(datetime.now(timezone.utc))}}
    if distributor_ids is not None:
        query["distributor_id"] = {"$in": distributor_ids}
    result = await db.product_promotions.update_many(
        query, {"$set": {"status": "expired", "updated_at": now_iso()}},
    )
    return result.modified_count


async def _active_promotions(distributor_ids: List[str]) -> dict:
    if not distributor_ids or getattr(db, "product_promotions", None) is None:
        return {}
    now = _promo_ts(datetime.now(timezone.utc))
    rows = await db.product_promotions.find({
        "distributor_id": {"$in": distributor_ids}, "status": {"$in": ["scheduled", "active"]},
        "starts_at": {"$lte": now}, "ends_at": {"$gt": now},
    }, {"_id": 0}).to_list(50000)
    return {row["product_id"]: row for row in rows}


async def send_promotion_expiry_reminders() -> None:
    """Notify connected stores once at <=2 days and once at <=1 day before a promotion ends."""
    now = datetime.now(timezone.utc)
    rows = await db.product_promotions.find({
        "status": {"$in": ["scheduled", "active"]},
        "starts_at": {"$lte": _promo_ts(now)}, "ends_at": {"$gt": _promo_ts(now)},
    }, {"_id": 0}).to_list(5000)
    for promo in rows:
        remaining = datetime.fromisoformat(promo["ends_at"]) - now
        for days, flag in ((1, "reminder_1d_sent"), (2, "reminder_2d_sent")):
            # The 2-day alert is skipped when the promo is already inside its last day.
            if remaining > timedelta(days=days) or promo.get(flag) or (days == 2 and remaining <= timedelta(days=1)):
                continue
            claimed = await db.product_promotions.update_one(
                {"id": promo["id"], flag: {"$ne": True}}, {"$set": {flag: True}},
            )
            if claimed.modified_count != 1:
                break
            product = await db.products.find_one({"id": promo["product_id"]}, {"_id": 0, "name": 1}) or {}
            stores = await db.store_distributor_connections.find(
                {"distributor_id": promo["distributor_id"], "status": "APPROVED"}, {"_id": 0, "store_id": 1},
            ).to_list(10000)
            label = "2 დღე" if days == 2 else "1 დღე"
            for store in stores:
                await notify(
                    store["store_id"],
                    f"⏳ აქცია იწურება! {product.get('name', '')} — დარჩა {label}. "
                    f"აქციური ფასი: ₾{float(promo['promo_price']):.2f}.",
                    "promo_expiring", product_id=promo["product_id"], distributor_id=promo["distributor_id"],
                    notification_id=f"promo-{promo['id']}-{days}d-{store['store_id']}", expires_at=promo["ends_at"],
                )
            break


async def promotion_expiry_loop():
    while True:
        try:
            await expire_product_promotions()
            await send_promotion_expiry_reminders()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Promotion expiry run failed")
        await asyncio.sleep(60)


async def _apply_partner_pricing(products: List[dict], store_id: str) -> List[dict]:
    """Expose list prices to all stores; apply private terms only after approval."""
    connections = await db.store_distributor_connections.find(
        {"store_id": store_id},
        {"_id": 0, "distributor_id": 1, "status": 1, "discount_percent": 1,
         "order_blocked": 1, "order_blocked_reason": 1, "order_blocked_reason_code": 1,
         "order_blocked_debt_amount": 1},
    ).to_list(5000)
    connection_status = {c["distributor_id"]: c.get("status") for c in connections}
    order_blocks = {
        c["distributor_id"]: c for c in connections if c.get("status") == "APPROVED" and c.get("order_blocked")
    }
    approved = {
        c["distributor_id"]: moneylib.dec(c.get("discount_percent") or 0)
        for c in connections if c.get("status") == "APPROVED"
    }
    custom = {
        c["product_id"]: moneylib.q(c["custom_price"])
        for c in await db.custom_prices.find(
            {"store_id": store_id, "distributor_id": {"$in": list(approved)}},
            {"_id": 0, "product_id": 1, "custom_price": 1},
        ).to_list(50000)
    } if approved else {}
    offer_collection = getattr(db, "product_offers", None)
    offers = {}
    if approved and offer_collection is not None:
        await _expire_product_offers(store_id=store_id, distributor_ids=list(approved))
        active_offers = await offer_collection.find({
            "store_id": store_id, "distributor_id": {"$in": list(approved)}, "status": "active",
        }, {"_id": 0, "distributor_id": 1, "product_id": 1, "offer_price": 1,
            "created_at": 1, "expiresAt": 1}).to_list(5000)
        offers = {(offer["distributor_id"], offer["product_id"]): offer for offer in active_offers}
    supplier_ids = list({product.get("supplier_id") for product in products if product.get("supplier_id")})
    suspended = {
        row["id"] for row in await db.users.find(
            {"id": {"$in": supplier_ids}, "role": "supplier", "status": "suspended"},
            {"_id": 0, "id": 1},
        ).to_list(len(supplier_ids))
    }
    promos = await _active_promotions(list(approved))
    for product in products:
        distributor_id = product.get("supplier_id")
        product["supplier_suspended"] = distributor_id in suspended
        if distributor_id not in approved:
            public_price = moneylib.as_json(moneylib.q(product.get("price_per_unit") or 0))
            product["base_price"] = public_price
            product["price"] = public_price
            product["price_per_unit"] = public_price
            product["isLocked"] = False
            product["can_order"] = False
            product["connection_status"] = connection_status.get(distributor_id)
            product["order_blocked"] = False
            continue
        base_price = moneylib.q(product.get("price_per_unit") or 0)
        offer = offers.get((distributor_id, product["id"]))
        regular_discount = approved[distributor_id]
        regular_price = custom.get(product["id"])
        regular_tiers = []
        if regular_price is None:
            factor = Decimal(1) - regular_discount / Decimal(100)
            regular_price = moneylib.q(base_price * factor)
            regular_tiers = [
                {**tier, "price": moneylib.as_json(moneylib.q(moneylib.dec(tier.get("price", 0)) * factor))}
                for tier in product.get("tier_pricing") or []
            ]
        has_personal_price = True
        if offer:
            price = moneylib.q(offer["offer_price"])
            product["tier_pricing"] = []
            product["active_offer"] = {
                "offer_price": moneylib.as_json(price), "created_at": offer.get("created_at"),
                "expiresAt": offer.get("expiresAt"),
                "regular_price": moneylib.as_json(regular_price),
                "regular_tier_pricing": regular_tiers,
            }
        elif product["id"] in custom:
            price = custom[product["id"]]
            product["tier_pricing"] = []
        else:
            has_personal_price = regular_discount > 0
            price = regular_price
            product["tier_pricing"] = regular_tiers
        promo = promos.get(product["id"])
        product["is_promo"] = False
        store_offer_applied = bool(offer)
        if promo:
            promo_price = moneylib.q(promo["promo_price"])
            product["is_promo"] = True
            product["active_promotion"] = {
                "promo_price": moneylib.as_json(promo_price), "starts_at": promo.get("starts_at"),
                "ends_at": promo.get("ends_at"),
            }
            # A store's own lower price is kept; otherwise the promo price applies.
            if not has_personal_price or price >= promo_price:
                price = promo_price
                product["tier_pricing"] = []
                store_offer_applied = False
        product["base_price"] = moneylib.as_json(base_price)
        product["price"] = moneylib.as_json(price)
        product["price_per_unit"] = moneylib.as_json(price)
        block = order_blocks.get(distributor_id)
        product["isLocked"] = bool(block) or product["supplier_suspended"]
        product["can_order"] = not product["isLocked"]
        product["connection_status"] = "APPROVED"
        if offer:
            product["active_offer_applied"] = store_offer_applied
        product["order_blocked"] = bool(block)
        if block:
            product["order_block_reason"] = block.get("order_blocked_reason", "")
            product["order_block_reason_code"] = block.get("order_blocked_reason_code", "")
            product["order_blocked_debt_amount"] = block.get("order_blocked_debt_amount", 0)
    for product in products:
        product.pop("applied_return_ids", None)
    return products


async def require_approved_distributor_connections(store_id: str, distributor_ids) -> None:
    required = {distributor_id for distributor_id in distributor_ids if distributor_id}
    if not required:
        return
    suspended = await db.users.find(
        {"id": {"$in": list(required)}, "role": "supplier", "status": "suspended"},
        {"_id": 0, "id": 1},
    ).to_list(len(required))
    if suspended:
        raise HTTPException(403, {
            "code": "DISTRIBUTOR_SUSPENDED",
            "message": "Ordering from this distributor is temporarily suspended.",
            "distributor_ids": [row["id"] for row in suspended],
        })
    rows = await db.store_distributor_connections.find(
        {"store_id": store_id, "distributor_id": {"$in": list(required)}, "status": "APPROVED"},
        {"_id": 0, "distributor_id": 1, "order_blocked": 1, "order_blocked_reason": 1,
         "order_blocked_debt_amount": 1},
    ).to_list(len(required))
    approved = {row["distributor_id"] for row in rows}
    blocked = [row for row in rows if row.get("order_blocked")]
    if blocked:
        raise HTTPException(403, {
            "code": "DISTRIBUTOR_ORDERS_FROZEN",
            "message": "Ordering from this distributor is temporarily blocked for this store.",
            "distributors": [{
                "id": row["distributor_id"], "reason": row.get("order_blocked_reason", ""),
                "debt_amount": row.get("order_blocked_debt_amount", 0),
            } for row in blocked],
        })
    missing = sorted(required - approved)
    if missing:
        raise HTTPException(403, {
            "code": "CONNECTION_REQUIRED",
            "message": "An approved distributor connection is required before ordering.",
            "distributor_ids": missing,
        })


async def require_minimum_order_amounts(items) -> None:
    totals = {}
    for supplier_id, unit_price, quantity in items:
        totals[supplier_id] = totals.get(supplier_id, moneylib.ZERO) + moneylib.q(
            moneylib.dec(unit_price) * quantity
        )
    suppliers = await db.users.find(
        {"id": {"$in": list(totals)}, "role": "supplier"},
        {"_id": 0, "id": 1, "business_name": 1, "minimum_order_enabled": 1, "minimum_order_amount": 1},
    ).to_list(len(totals) or 1)
    for supplier in suppliers:
        amount = supplier.get("minimum_order_amount")
        if not supplier.get("minimum_order_enabled") or amount is None:
            continue
        try:
            minimum = moneylib.q(amount)
        except moneylib.MoneyError as error:
            logger.error("Invalid minimum order amount configured for distributor %s", supplier["id"])
            raise HTTPException(503, "A distributor's minimum-order settings are invalid.") from error
        total = totals[supplier["id"]]
        if total < minimum:
            raise HTTPException(409, {
                "code": "MINIMUM_ORDER_NOT_MET",
                "message": f"ამ დისტრიბუტორთან შეკვეთის მინიმალური თანხაა {minimum:.2f} ₾. "
                           f"შეკვეთის გასაფორმებლად კალათაში დაამატეთ კიდევ {minimum - total:.2f} ₾-ის პროდუქცია.",
                "distributor_id": supplier["id"],
                "minimum": moneylib.as_json(minimum),
                "subtotal": moneylib.as_json(total),
                "missing": moneylib.as_json(minimum - total),
            })


@api.post("/cart/prices")
async def refresh_cart_product_prices(
    body: CartPriceRefreshIn,
    user: dict = Depends(require_role("retailer")),
):
    store_id = store_owner_id(user)
    products = await db.products.find(
        {"id": {"$in": body.product_ids}}, {"_id": 0},
    ).to_list(len(body.product_ids))
    city = await _retailer_city(user)
    if body.branch_id:
        city = await _store_city(user, await resolve_store_branch(user, body.branch_id))
    routing_address = await _store_routing_address(user, body.branch_id, user.get("address") or "")
    products = await _apply_regional_product_stock(products, city, fallback_address=routing_address or " ", include_missing=True)
    priced_products = await _apply_partner_pricing(products, store_id)
    supplier_ids = list({p["supplier_id"] for p in priced_products if p.get("supplier_id")})
    suppliers = await db.users.find(
        {"id": {"$in": supplier_ids}, "role": "supplier"},
        {"_id": 0, "id": 1, "minimum_order_enabled": 1, "minimum_order_amount": 1},
    ).to_list(len(supplier_ids) or 1)
    minimums = {supplier["id"]: supplier for supplier in suppliers}
    terms_docs = await db.credit_terms.find(
        {"supplier_id": {"$in": supplier_ids}, "retailer_id": store_id}, {"_id": 0},
    ).to_list(len(supplier_ids) + 1) if supplier_ids else []
    terms_by_supplier = {}
    for terms in terms_docs:
        supplier_id = terms["supplier_id"]
        if supplier_id in terms_by_supplier:
            raise HTTPException(409, "Consignment terms are inconsistent; contact the distributor.")
        terms_by_supplier[supplier_id] = terms
    return [{
        "id": product["id"],
        "supplier_id": product.get("supplier_id"),
        "supplier_name": product.get("supplier_name", ""),
        "name": product.get("name", ""),
        "image": product.get("image", ""),
        "moq": product.get("moq", 1),
        "stock": product.get("stock"),
        "price_per_unit": product.get("price_per_unit", 0),
        "tier_pricing": product.get("tier_pricing", []),
        "base_price": product.get("base_price"),
        "active_offer": product.get("active_offer"),
        "active_offer_applied": product.get("active_offer_applied", False),
        "is_promo": product.get("is_promo", False),
        "active_promotion": product.get("active_promotion"),
        "can_order": product.get("can_order", False),
        "order_blocked": product.get("order_blocked", False),
        "order_block_reason": product.get("order_block_reason", ""),
        "order_blocked_debt_amount": product.get("order_blocked_debt_amount", 0),
        "minimum_order_enabled": minimums.get(product.get("supplier_id"), {}).get("minimum_order_enabled", False),
        "minimum_order_amount": minimums.get(product.get("supplier_id"), {}).get("minimum_order_amount"),
        "consignment_enabled": terms_by_supplier.get(product.get("supplier_id"), {}).get(
            "consignment_enabled", bool(terms_by_supplier.get(product.get("supplier_id"))),
        ),
        "consignment_credit_limit": terms_by_supplier.get(product.get("supplier_id"), {}).get("credit_limit", 0),
        "consignment_payment_due_days": terms_by_supplier.get(product.get("supplier_id"), {}).get(
            "payment_due_days", 14,
        ),
    } for product in priced_products]


def store_order_unit_price(product: dict, quantity: int) -> float:
    unit_price = moneylib.q(product.get("price_per_unit", product.get("price", 0)))
    for tier in sorted(product.get("tier_pricing") or [], key=lambda entry: int(entry.get("min_qty", 0))):
        if quantity >= int(tier.get("min_qty", 0)):
            unit_price = moneylib.q(tier.get("price", unit_price))
    return moneylib.as_json(unit_price)


def store_order_list_price(product: dict, quantity: int, raw_product: Optional[dict] = None) -> float:
    offer = product.get("active_offer")
    if offer and product.get("active_offer_applied"):
        regular_product = {
            "price_per_unit": offer.get("regular_price", product.get("base_price", 0)),
            "tier_pricing": offer.get("regular_tier_pricing", []),
        }
        return store_order_unit_price(regular_product, quantity)
    return store_order_unit_price(raw_product or product, quantity)


@api.post("/connections/request", status_code=201)
async def request_connection(body: ConnectionRequestIn, user: dict = Depends(require_role("retailer"))):
    require_store_owner(user)
    store_id = store_owner_id(user)
    distributor = await db.users.find_one(
        {"id": body.distributor_id, "role": "supplier"}, {"_id": 0, "id": 1, "supplier_id": 1},
    )
    if not distributor or distributor.get("supplier_id"):
        raise HTTPException(404, "Distributor not found")
    existing = await db.store_distributor_connections.find_one(
        {"store_id": store_id, "distributor_id": body.distributor_id}, {"_id": 0},
    )
    if existing and existing["status"] in ("PENDING", "APPROVED"):
        raise HTTPException(409, f"Connection already {existing['status'].lower()}")
    now = now_iso()
    previous_status = existing.get("status") if existing else None
    connection = await db.store_distributor_connections.find_one_and_update(
        {"store_id": store_id, "distributor_id": body.distributor_id},
        {"$set": {
            "status": "PENDING", "requested_by_role": "retailer", "requested_by": store_id,
            "updated_at": now,
        },
         "$setOnInsert": {"id": str(uuid.uuid4()), "created_at": now, "discount_percent": 0}},
        upsert=True, return_document=True, projection={"_id": 0},
    )
    await log_connection_event(connection, user, "request_sent", previous_status, "PENDING")
    store_name = user.get("business_name") or user.get("name") or "მაღაზია"
    await notify(
        body.distributor_id,
        f"📦 {store_name}-მ გამოგზავნა პარტნიორობის მოთხოვნა.",
        "connection_request",
    )
    return connection


@api.get("/connections/discover-stores")
async def discover_stores(
    city: Optional[str] = None,
    sector: Optional[str] = None,
    business_type: Optional[str] = None,
    search: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    distributor_id = _require_distributor_owner(user)
    query = {
        "role": "retailer", "status": "active",
        "store_access_role": {"$in": ["global_admin", None]},
    }
    if city and city.strip():
        query["city"] = _canon_city(city)
    stores = await db.users.find(query, {
        "_id": 0, "id": 1, "name": 1, "business_name": 1, "city": 1,
        "establishment_type": 1, "establishment_type_other": 1, "entityGroup": 1,
        "is_retail": 1,
    }).sort("business_name", 1).to_list(5000)
    requested_sector = _normalize_business_sector(sector) if sector and sector.strip() else None
    requested_type = business_type.strip().upper() if business_type and business_type.strip() else None
    search_term = search.strip().casefold() if search and search.strip() else ""
    filtered = []
    for store in stores:
        establishment = store.get("establishment_type") or ""
        store_sector = _normalize_business_sector(establishment)
        store_type = store.get("entityGroup") or ("RETAIL" if store.get("is_retail") else _entity_group_for_type(establishment))
        if requested_sector and store_sector != requested_sector:
            continue
        if requested_type and store_type != requested_type:
            continue
        if search_term and search_term not in " ".join((store.get("business_name", ""), store.get("name", ""), establishment, store.get("city", ""))).casefold():
            continue
        store["sector"] = store_sector
        store["business_type"] = store_type
        filtered.append(store)

    connections = await db.store_distributor_connections.find({
        "distributor_id": distributor_id,
        "store_id": {"$in": [store["id"] for store in filtered]},
    }, {"_id": 0, "id": 1, "store_id": 1, "status": 1, "requested_by_role": 1}).to_list(5000) if filtered else []
    by_store = {connection["store_id"]: connection for connection in connections}
    return [{
        **store,
        "connection_id": by_store.get(store["id"], {}).get("id"),
        "connection_status": by_store.get(store["id"], {}).get("status"),
        "requested_by_role": by_store.get(store["id"], {}).get("requested_by_role"),
    } for store in filtered[:500]]


@api.post("/connections/invite", status_code=201)
async def invite_store(body: ConnectionInviteIn, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    store = await db.users.find_one({
        "id": body.store_id, "role": "retailer", "status": "active",
        "store_access_role": {"$in": ["global_admin", None]},
    }, {"_id": 0, "id": 1, "business_name": 1, "name": 1})
    if not store:
        raise HTTPException(404, "Store not found.")
    existing = await db.store_distributor_connections.find_one(
        {"store_id": body.store_id, "distributor_id": distributor_id}, {"_id": 0},
    )
    if existing and existing.get("status") in {"PENDING", "APPROVED"}:
        raise HTTPException(409, f"Connection already {existing['status'].lower()}.")
    now = now_iso()
    connection = await db.store_distributor_connections.find_one_and_update(
        {"store_id": body.store_id, "distributor_id": distributor_id},
        {"$set": {
            "status": "PENDING", "requested_by_role": "supplier", "requested_by": distributor_id,
            "updated_at": now,
        }, "$setOnInsert": {
            "id": str(uuid.uuid4()), "created_at": now, "discount_percent": 0,
        }},
        upsert=True, return_document=True, projection={"_id": 0},
    )
    await log_connection_event(connection, user, "invitation_sent", existing.get("status") if existing else None, "PENDING")
    store_name = user.get("business_name") or user.get("name") or "დისტრიბუტორი"
    await notify(body.store_id, f"{store_name}-მა თანამშრომლობის მოწვევა გამოგიგზავნათ.", "connection_invitation")
    return connection


@api.patch("/connections/respond-invitation")
async def respond_to_connection_invitation(
    body: ConnectionInvitationResponseIn,
    user: dict = Depends(require_role("retailer")),
):
    require_store_owner(user)
    store_id = store_owner_id(user)
    connection = await db.store_distributor_connections.find_one({
        "id": body.connection_id, "store_id": store_id, "status": "PENDING",
        "requested_by_role": "supplier",
    }, {"_id": 0})
    if not connection:
        raise HTTPException(404, "Pending distributor invitation not found.")
    now = now_iso()
    result = await db.store_distributor_connections.update_one(
        {"id": body.connection_id, "store_id": store_id, "status": "PENDING", "requested_by_role": "supplier"},
        {"$set": {"status": body.status, "updated_at": now}},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Invitation changed. Refresh and try again.")
    await log_connection_event(connection, user, "invitation_accepted" if body.status == "APPROVED" else "invitation_rejected", "PENDING", body.status)
    await notify(
        connection["distributor_id"],
        "მაღაზიამ თანამშრომლობის მოწვევა მიიღო." if body.status == "APPROVED" else "მაღაზიამ თანამშრომლობის მოწვევა უარყო.",
        "connection_invitation_" + body.status.lower(),
    )
    return {**connection, "status": body.status, "updated_at": now}


@api.patch("/connections/approve")
async def approve_connection(body: ConnectionApproveIn, user: dict = Depends(require_role("supplier"))):
    if user.get("supplier_access_role") == "branch_manager":
        raise HTTPException(403, "Only the distributor owner can manage partner pricing.")
    distributor_id = supplier_owner_id(user)
    connection = await db.store_distributor_connections.find_one(
        {"store_id": body.store_id, "distributor_id": distributor_id}, {"_id": 0},
    )
    if not connection:
        raise HTTPException(404, "Connection request not found")
    if connection.get("status") == "PENDING" and connection.get("requested_by_role") == "supplier":
        raise HTTPException(409, "The store must respond to this distributor invitation.")
    if connection.get("status") == "REJECTED" or (connection.get("status") == "APPROVED" and body.status != "APPROVED"):
        raise HTTPException(409, "This connection cannot transition from its current status.")
    if connection.get("status") not in {"PENDING", "APPROVED"}:
        raise HTTPException(409, "This connection cannot be changed from its current status.")

    if body.custom_prices:
        product_ids = [p.product_id for p in body.custom_prices]
        owned = {
            p["id"] for p in await db.products.find(
                {"id": {"$in": product_ids}, "supplier_id": distributor_id}, {"_id": 0, "id": 1},
            ).to_list(len(product_ids))
        }
        unknown = set(product_ids) - owned
        if unknown:
            raise HTTPException(400, f"Products not owned by this distributor: {sorted(unknown)}")

    now = now_iso()
    update = {"status": body.status, "updated_at": now}
    if body.discount_percent is not None:
        update["discount_percent"] = body.discount_percent
    elif body.status == "APPROVED":
        update["discount_percent"] = 0
    result = await db.store_distributor_connections.update_one(
        {"store_id": body.store_id, "distributor_id": distributor_id, "status": connection["status"]},
        {"$set": update},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Connection changed. Refresh and try again.")
    if body.status == "APPROVED":
        await db.custom_prices.delete_many({"store_id": body.store_id, "distributor_id": distributor_id})
    if body.status == "APPROVED" and body.custom_prices:
        await db.custom_prices.bulk_write([
            UpdateOne(
                {"distributor_id": distributor_id, "store_id": body.store_id, "product_id": p.product_id},
                {"$set": {"custom_price": p.custom_price, "updated_at": now},
                 "$setOnInsert": {"id": str(uuid.uuid4())}},
                upsert=True,
            ) for p in body.custom_prices
        ])
    if connection.get("status") != body.status:
        await log_connection_event(connection, user, "request_" + body.status.lower(), connection.get("status"), body.status)
        verb = "approved" if body.status == "APPROVED" else "declined"
        verb_ka = "დადასტურდა" if verb == "approved" else "უარყოფილია"
        await notify(body.store_id, f"თქვენი პარტნიორობის მოთხოვნა {verb_ka}.", "connection_" + verb)
    return {**connection, **update}


class ConnectionRespondIn(BaseModel):
    connectionId: str = Field(min_length=1)
    status: str
    customDiscountPercent: Optional[float] = Field(default=None, ge=0, le=100)
    customPrices: List[dict] = []


@api.patch("/connections/respond")
async def respond_connection(body: ConnectionRespondIn, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    connection = await db.store_distributor_connections.find_one(
        {"id": body.connectionId, "distributor_id": distributor_id}, {"_id": 0},
    )
    if not connection:
        raise HTTPException(404, "Connection request not found")
    try:
        prices = [
            CustomPriceIn(product_id=str(i.get("productId") or ""), custom_price=i.get("customPrice"))
            for i in body.customPrices
        ]
        payload = ConnectionApproveIn(
            store_id=connection["store_id"], status=body.status,
            discount_percent=body.customDiscountPercent, custom_prices=prices,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    await approve_connection(payload, user)
    return {"message": "გადაწყვეტილება წარმატებით შენახულია!"}


@api.delete("/connections/{connection_id}")
async def delete_connection(connection_id: str, user: dict = Depends(require_role("supplier", "retailer"))):
    if user["role"] == "supplier":
        side = {"distributor_id": _require_distributor_owner(user)}
    else:
        require_store_owner(user)
        side = {"store_id": store_owner_id(user)}
    connection = await db.store_distributor_connections.find_one({"id": connection_id, **side}, {"_id": 0})
    if not connection:
        raise HTTPException(404, "Connection not found")
    pair = {"store_id": connection["store_id"], "distributor_id": connection["distributor_id"]}
    await log_connection_event(connection, user, "connection_removed", connection.get("status"), "REMOVED")
    await db.custom_prices.delete_many(pair)
    await db.store_distributor_connections.delete_one({"id": connection_id})
    other_id = connection["store_id"] if user["role"] == "supplier" else connection["distributor_id"]
    await notify(other_id, "პარტნიორობა გაუქმდა.", "connection_removed")
    return {"ok": True}


class StorePricingIn(BaseModel):
    discount_percent: float = Field(default=0, ge=0, le=100)
    # custom_price None clears the override for that product
    custom_prices: List[dict] = []


class ProductOfferIn(BaseModel):
    product_id: str = Field(min_length=1)
    offer_price: float = Field(ge=0)
    store_ids: List[str] = Field(min_length=1)
    duration_days: Optional[int] = Field(default=3, ge=1, le=365)
    expires_at: Optional[datetime] = None

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value):
        if value is not None and (value.tzinfo is None or value <= datetime.now(timezone.utc)):
            raise ValueError("Offer expiry must be a future timezone-aware date.")
        return value


class PriceNegotiationIn(BaseModel):
    product_id: str = Field(min_length=1)
    quantity: int = Field(ge=1)
    proposed_price: float = Field(ge=0)
    comment: str = Field(default="", max_length=2000)


class PriceNegotiationResponseIn(BaseModel):
    action: str
    counter_price: Optional[float] = Field(default=None, ge=0)
    comment: str = Field(default="", max_length=2000)

    @field_validator("action")
    @classmethod
    def validate_action(cls, value):
        normalized = (value or "").upper()
        if normalized not in {"ACCEPT", "COUNTER", "REJECT"}:
            raise ValueError("action must be ACCEPT, COUNTER, or REJECT")
        return normalized


def _require_distributor_owner(user: dict) -> str:
    if user.get("supplier_access_role") == "branch_manager":
        raise HTTPException(403, "Only the distributor owner can manage partner pricing.")
    return supplier_owner_id(user)


@api.get("/supplier/offers/products")
async def list_offer_products(user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    products = await db.products.find(
        {"supplier_id": distributor_id},
        {"_id": 0, "id": 1, "name": 1, "price_per_unit": 1},
    ).to_list(5000)
    return products


@api.get("/supplier/offers")
async def list_product_offers(user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    await _expire_product_offers(distributor_id=distributor_id)
    offers = await db.product_offers.find(
        {"distributor_id": distributor_id}, {"_id": 0},
    ).sort("created_at", -1).to_list(2000)
    history = await db.product_offer_history.find(
        {"distributor_id": distributor_id}, {"_id": 0},
    ).sort("at", -1).to_list(2000)
    product_ids = list({row.get("product_id") for row in [*offers, *history] if row.get("product_id")})
    store_ids = list({row.get("store_id") for row in [*offers, *history] if row.get("store_id")})
    products = {
        product["id"]: product for product in await db.products.find(
            {"id": {"$in": product_ids}}, {"_id": 0, "id": 1, "name": 1},
        ).to_list(len(product_ids) or 1)
    }
    stores = {
        store["id"]: store for store in await db.users.find(
            {"id": {"$in": store_ids}}, {"_id": 0, "id": 1, "name": 1, "business_name": 1},
        ).to_list(len(store_ids) or 1)
    }
    for row in [*offers, *history]:
        row["product_name"] = products.get(row.get("product_id"), {}).get("name", row.get("product_id", ""))
        store = stores.get(row.get("store_id"), {})
        row["store_name"] = store.get("business_name") or store.get("name") or row.get("store_id", "")
    return {"offers": offers, "history": history}


@api.post("/supplier/offers", status_code=201)
async def send_product_offer(body: ProductOfferIn, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    product = await db.products.find_one(
        {"id": body.product_id, "supplier_id": distributor_id},
        {"_id": 0, "id": 1, "name": 1, "price_per_unit": 1},
    )
    if not product:
        raise HTTPException(404, "Product not found")
    store_ids = list(dict.fromkeys(body.store_ids))
    connections = await db.store_distributor_connections.find(
        {"store_id": {"$in": store_ids}, "distributor_id": distributor_id, "status": "APPROVED"},
        {"_id": 0, "store_id": 1},
    ).to_list(len(store_ids))
    approved_ids = {c["store_id"] for c in connections}
    if approved_ids != set(store_ids):
        raise HTTPException(400, "Offers can only be sent to approved partner stores")

    await _expire_product_offers(distributor_id=distributor_id)
    now = now_iso()
    expires_at = body.expires_at.astimezone(timezone.utc) if body.expires_at else (
        datetime.now(timezone.utc) + timedelta(days=body.duration_days or 3)
    )
    offers_collection = db.product_offers
    history_collection = db.product_offer_history
    for store_id in store_ids:
        query = {"distributor_id": distributor_id, "store_id": store_id, "product_id": body.product_id}
        previous = await offers_collection.find_one(query, {"_id": 0})
        if previous and previous.get("status") == "active":
            await history_collection.insert_one(_offer_history_event(previous, "replaced", user, now))
        offer = {
            "id": (previous or {}).get("id") or str(uuid.uuid4()),
            **query,
            "offer_price": moneylib.as_json(moneylib.q(body.offer_price)),
            "created_at": now,
            "updated_at": now,
            "expiresAt": expires_at.isoformat(),
            "status": "active",
        }
        await offers_collection.update_one(query, {"$set": offer}, upsert=True)
        await history_collection.insert_one(_offer_history_event(offer, "sent", user, now))
    distributor = await db.users.find_one(
        {"id": distributor_id}, {"_id": 0, "business_name": 1, "name": 1},
    ) or {}
    distributor_name = distributor.get("business_name") or distributor.get("name") or "დისტრიბუტორმა"
    base_price = float(product.get("price_per_unit") or 0)
    for store_id in store_ids:
        await notify(
            store_id,
            f"🏷️ {distributor_name}-მ გამოგიგზავნათ სპეციალური შეთავაზება პროდუქტზე: "
            f"{product['name']}! ძველი ფასი: ₾{base_price:.2f} -> ახალი ფასი: ₾{body.offer_price:.2f}.",
            "product_offer",
            product_id=body.product_id,
            distributor_id=distributor_id,
            expires_at=expires_at.isoformat(),
        )
    return {"ok": True, "sent_count": len(store_ids)}


@api.delete("/supplier/offers/{offer_id}")
async def cancel_product_offer(offer_id: str, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    await _expire_product_offers(distributor_id=distributor_id)
    offer = await db.product_offers.find_one({"id": offer_id, "distributor_id": distributor_id}, {"_id": 0})
    if not offer:
        raise HTTPException(404, "Product offer not found.")
    if offer.get("status") != "active":
        raise HTTPException(409, "Only an active product offer can be cancelled.")
    now = now_iso()
    result = await db.product_offers.update_one(
        {"id": offer_id, "distributor_id": distributor_id, "status": "active"},
        {"$set": {"status": "cancelled", "updated_at": now}},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Offer changed. Refresh and try again.")
    await db.product_offer_history.insert_one(_offer_history_event(offer, "cancelled", user, now))
    await notify(
        offer["store_id"], "დისტრიბუტორმა სპეციალური პროდუქტის შეთავაზება გააუქმა.",
        "product_offer_cancelled", product_id=offer["product_id"], distributor_id=distributor_id,
    )
    return {"ok": True, "status": "cancelled"}


class PromotionIn(BaseModel):
    product_id: str = Field(min_length=1)
    promo_price: float = Field(gt=0)
    starts_at: datetime
    ends_at: datetime

    @model_validator(mode="after")
    def _valid_window(self):
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise ValueError("Promotion dates must include a timezone.")
        if self.ends_at <= self.starts_at:
            raise ValueError("Promotion end must be after its start.")
        if self.ends_at <= datetime.now(timezone.utc):
            raise ValueError("Promotion end must be in the future.")
        return self


@api.get("/supplier/promotions")
async def list_promotions(user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    await expire_product_promotions([distributor_id])
    rows = await db.product_promotions.find(
        {"distributor_id": distributor_id}, {"_id": 0},
    ).sort("created_at", -1).to_list(2000)
    product_ids = list({row["product_id"] for row in rows})
    products = {
        p["id"]: p for p in await db.products.find(
            {"id": {"$in": product_ids}}, {"_id": 0, "id": 1, "name": 1, "price_per_unit": 1},
        ).to_list(len(product_ids) or 1)
    }
    for row in rows:
        product = products.get(row["product_id"], {})
        row["product_name"] = product.get("name", row["product_id"])
        row["base_price"] = product.get("price_per_unit")
    return rows


@api.post("/supplier/promotions", status_code=201)
async def create_promotion(body: PromotionIn, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    product = await db.products.find_one(
        {"id": body.product_id, "supplier_id": distributor_id}, {"_id": 0, "id": 1, "price_per_unit": 1},
    )
    if not product:
        raise HTTPException(404, "Product not found")
    promo_price = moneylib.q(body.promo_price)
    if promo_price >= moneylib.q(product.get("price_per_unit") or 0):
        raise HTTPException(400, "Promo price must be lower than the regular price.")
    now = now_iso()
    await db.product_promotions.update_many(
        {"distributor_id": distributor_id, "product_id": body.product_id, "status": {"$in": ["scheduled", "active"]}},
        {"$set": {"status": "cancelled", "updated_at": now}},
    )
    promo = {
        "id": str(uuid.uuid4()), "distributor_id": distributor_id, "product_id": body.product_id,
        "promo_price": moneylib.as_json(promo_price),
        "starts_at": _promo_ts(body.starts_at), "ends_at": _promo_ts(body.ends_at),
        "status": "scheduled", "broadcast_at": None, "created_at": now, "updated_at": now,
    }
    await db.product_promotions.insert_one(dict(promo))
    return promo


@api.delete("/supplier/promotions/{promotion_id}")
async def cancel_promotion(promotion_id: str, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    result = await db.product_promotions.update_one(
        {"id": promotion_id, "distributor_id": distributor_id, "status": {"$in": ["scheduled", "active"]}},
        {"$set": {"status": "cancelled", "updated_at": now_iso()}},
    )
    if result.modified_count != 1:
        raise HTTPException(404, "Active promotion not found.")
    return {"ok": True, "status": "cancelled"}


@api.post("/supplier/promotions/{promotion_id}/broadcast")
async def broadcast_promotion(promotion_id: str, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    await expire_product_promotions([distributor_id])
    promo = await db.product_promotions.find_one(
        {"id": promotion_id, "distributor_id": distributor_id}, {"_id": 0},
    )
    if not promo:
        raise HTTPException(404, "Promotion not found")
    if promo["status"] not in ("scheduled", "active"):
        raise HTTPException(409, "Only a running or scheduled promotion can be broadcast.")
    claimed = await db.product_promotions.update_one(
        {"id": promotion_id, "broadcast_at": None}, {"$set": {"broadcast_at": now_iso()}},
    )
    if claimed.modified_count != 1:
        raise HTTPException(409, "This promotion was already broadcast.")
    product = await db.products.find_one(
        {"id": promo["product_id"]}, {"_id": 0, "name": 1, "price_per_unit": 1},
    ) or {}
    distributor = await db.users.find_one(
        {"id": distributor_id}, {"_id": 0, "business_name": 1, "name": 1},
    ) or {}
    distributor_name = distributor.get("business_name") or distributor.get("name") or "დისტრიბუტორმა"
    connections = await db.store_distributor_connections.find(
        {"distributor_id": distributor_id, "status": "APPROVED"}, {"_id": 0, "store_id": 1},
    ).to_list(10000)
    text = (
        f"🔥 აქცია! {distributor_name}: {product.get('name', '')} — "
        f"₾{float(product.get('price_per_unit') or 0):.2f} -> ₾{float(promo['promo_price']):.2f}. "
        f"მოქმედებს {promo['ends_at'][:16].replace('T', ' ')}-მდე."
    )
    for connection in connections:
        await notify(
            connection["store_id"], text, "promo", product_id=promo["product_id"],
            distributor_id=distributor_id, expires_at=promo["ends_at"],
        )
    return {"ok": True, "sent_count": len(connections)}


async def _create_negotiated_order(negotiation: dict, final_price: float) -> dict:
    retailer = await db.users.find_one(
        {"id": negotiation["store_id"], "role": "retailer"}, {"_id": 0},
    )
    if not retailer:
        raise HTTPException(404, "Store not found")
    negotiation_note = f"ფასზე შეთანხმება #{negotiation['id']}"
    existing_order = await db.orders.find_one(
        {"retailer_id": negotiation["store_id"], "notes": negotiation_note}, {"_id": 0},
    )
    if existing_order:
        return existing_order
    product = await db.products.find_one(
        {"id": negotiation["product_id"], "supplier_id": negotiation["distributor_id"]},
        {"_id": 0, "id": 1, "name": 1, "image": 1, "stock": 1},
    )
    if not product:
        raise HTTPException(404, "პროდუქტი ვერ მოიძებნა")
    retailer.setdefault("business_name", retailer.get("name") or "მაღაზია")
    address = (retailer.get("address") or "").strip()
    if not address:
        raise HTTPException(400, "შეკვეთის შესაქმნელად მაღაზიის მისამართი სავალდებულოა")
    quantity = int(negotiation["quantity"])

    async def current_stock() -> int:
        branch_id = await resolve_store_branch(retailer, None)
        routing_address = await _store_routing_address(retailer, branch_id, address)
        city = await _store_city(retailer, branch_id)
        warehouse_id = await _warehouse_for_supplier_location(
            negotiation["distributor_id"], routing_address, city,
        )
        return await available_product_stock(
            negotiation["distributor_id"], product["id"], warehouse_id, product.get("stock", 0),
        )

    def insufficient_stock(stock: int) -> HTTPException:
        return HTTPException(409, f"❌ საწყობში არ არის საკმარისი რაოდენობა. მიმდინარე მარაგი: {stock} ცალი.")

    stock = await current_stock()
    if stock < quantity:
        raise insufficient_stock(stock)
    order_body = OrderIn(items=[OrderItem(
        product_id=product["id"],
        name=product["name"],
        image=product.get("image") or "",
        supplier_id=negotiation["distributor_id"],
        quantity=int(negotiation["quantity"]),
        unit_price=float(final_price),
    )], delivery_address=address, notes=negotiation_note)
    try:
        result = await create_order(order_body, retailer)
    except HTTPException as exc:
        if exc.status_code == 409 and "stock" in str(exc.detail).lower():
            raise insufficient_stock(await current_stock())
        raise
    if not result.get("orders"):
        raise HTTPException(500, "შეკვეთის შექმნა ვერ მოხერხდა")
    return result["orders"][0]


@api.post("/price-negotiations", status_code=201)
async def create_price_negotiation(body: PriceNegotiationIn, user: dict = Depends(require_role("retailer"))):
    require_store_owner(user)
    distributor_id = (await db.products.find_one(
        {"id": body.product_id}, {"_id": 0, "supplier_id": 1},
    ) or {}).get("supplier_id")
    if not distributor_id:
        raise HTTPException(404, "Product not found")
    store_id = store_owner_id(user)
    connection = await db.store_distributor_connections.find_one(
        {"store_id": store_id, "distributor_id": distributor_id, "status": "APPROVED"}, {"_id": 0, "id": 1},
    )
    if not connection:
        raise HTTPException(403, "An approved distributor connection is required to negotiate prices")
    await require_approved_distributor_connections(store_id, [distributor_id])
    product = await db.products.find_one(
        {"id": body.product_id, "supplier_id": distributor_id}, {"_id": 0, "name": 1},
    )
    negotiation_id = str(uuid.uuid4())
    now = now_iso()
    negotiation = {
        "id": negotiation_id,
        "store_id": store_id,
        "distributor_id": distributor_id,
        "product_id": body.product_id,
        "product_name": product["name"],
        "quantity": body.quantity,
        "proposed_price": body.proposed_price,
        "comment": body.comment.strip(),
        "status": "PENDING",
        "history": [{
            "by": "store", "action": "REQUESTED", "price": body.proposed_price,
            "comment": body.comment.strip(), "at": now,
        }],
        "created_at": now,
        "updated_at": now,
    }
    await db.price_negotiations.insert_one(dict(negotiation))
    store_name = user.get("business_name") or user.get("name") or "მაღაზია"
    await notify(
        distributor_id,
        f"💬 {store_name}-მ გამოგიგზავნათ ფასზე მოთხოვნა პროდუქტზე {product['name']}: "
        f"{body.quantity} ცალი, ₾{body.proposed_price:.2f}.",
        "negotiation_request",
        negotiation_id=negotiation_id,
    )
    return negotiation


@api.get("/supplier/price-negotiations")
async def list_supplier_price_negotiations(user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    negotiations = await db.price_negotiations.find(
        {"distributor_id": distributor_id, "status": "PENDING"},
        {"_id": 0},
    ).sort("updated_at", -1).to_list(2000)
    stores = {
        item["id"]: item for item in await db.users.find(
            {"id": {"$in": [n["store_id"] for n in negotiations]}},
            {"_id": 0, "id": 1, "name": 1, "business_name": 1, "email": 1, "phone": 1},
        ).to_list(2000)
    }
    return [{**n, "store": stores.get(n["store_id"], {})} for n in negotiations]


@api.get("/price-negotiations/mine")
async def list_my_price_negotiations(user: dict = Depends(require_role("retailer"))):
    store_id = store_owner_id(user)
    negotiations = await db.price_negotiations.find(
        {"store_id": store_id, "status": {"$in": ["PENDING", "COUNTERED"]}},
        {"_id": 0},
    ).sort("updated_at", -1).to_list(2000)
    distributors = {
        item["id"]: item for item in await db.users.find(
            {"id": {"$in": [n["distributor_id"] for n in negotiations]}},
            {"_id": 0, "id": 1, "name": 1, "business_name": 1},
        ).to_list(2000)
    }
    return [{**n, "distributor": distributors.get(n["distributor_id"], {})} for n in negotiations]


@api.post("/price-negotiations/{negotiation_id}/supplier-response")
async def respond_to_price_negotiation(
    negotiation_id: str,
    body: PriceNegotiationResponseIn,
    user: dict = Depends(require_role("supplier")),
):
    distributor_id = _require_distributor_owner(user)
    negotiation = await db.price_negotiations.find_one(
        {"id": negotiation_id, "distributor_id": distributor_id, "status": "PENDING"}, {"_id": 0},
    )
    if not negotiation:
        raise HTTPException(404, "Open price negotiation not found")
    now = now_iso()
    if body.action == "COUNTER":
        if body.counter_price is None:
            raise HTTPException(422, "counter_price is required for a counter-offer")
        event = {"by": "distributor", "action": "COUNTERED", "price": body.counter_price,
                 "comment": body.comment.strip(), "at": now}
        result = await db.price_negotiations.update_one(
            {"id": negotiation_id, "status": "PENDING"},
            {"$set": {"status": "COUNTERED", "counter_price": body.counter_price,
                      "counter_comment": body.comment.strip(), "updated_at": now},
             "$push": {"history": event}},
        )
        if not result.modified_count:
            raise HTTPException(409, "Price negotiation is already being handled")
        distributor = await db.users.find_one({"id": distributor_id}, {"_id": 0, "name": 1, "business_name": 1}) or {}
        distributor_name = distributor.get("business_name") or distributor.get("name") or "დისტრიბუტორმა"
        await notify(
            negotiation["store_id"],
            f"💬 {distributor_name}-მ გამოგიგზავნათ საპასუხო შეთავაზება პროდუქტზე "
            f"{negotiation['product_name']}: {body.counter_price:.2f} ₾.",
            "negotiation_counter",
            negotiation_id=negotiation_id,
        )
        return {"ok": True, "status": "COUNTERED"}
    if body.action == "REJECT":
        result = await db.price_negotiations.update_one(
            {"id": negotiation_id, "status": "PENDING"},
            {"$set": {"status": "REJECTED", "updated_at": now},
             "$push": {"history": {"by": "distributor", "action": "REJECTED", "at": now}}},
        )
        if not result.modified_count:
            raise HTTPException(409, "Price negotiation is already being handled")
        await notify(negotiation["store_id"], "დისტრიბუტორმა უარყო სპეციალური ფასის მოთხოვნა.",
                     "negotiation_rejected", negotiation_id=negotiation_id)
        return {"ok": True, "status": "REJECTED"}

    result = await db.price_negotiations.update_one(
        {"id": negotiation_id, "status": "PENDING"},
        {"$set": {"status": "PROCESSING", "agreed_price": negotiation["proposed_price"], "updated_at": now}},
    )
    if not result.modified_count:
        raise HTTPException(409, "Price negotiation is already being handled")
    try:
        order = await _create_negotiated_order(negotiation, float(negotiation["proposed_price"]))
    except Exception:
        await db.price_negotiations.update_one(
            {"id": negotiation_id, "status": "PROCESSING"}, {"$set": {"status": "PENDING", "updated_at": now_iso()}},
        )
        raise
    await db.price_negotiations.update_one(
        {"id": negotiation_id, "status": "PROCESSING"},
        {"$set": {"status": "ACCEPTED", "order_id": order["id"], "updated_at": now_iso()},
         "$push": {"history": {"by": "distributor", "action": "ACCEPTED", "price": negotiation["proposed_price"], "at": now}}},
    )
    await notify(negotiation["store_id"], f"მოთხოვნა მიღებულია. შეიქმნა შეკვეთა №{order['order_no']}.",
                 "negotiation_accepted", order_id=order["id"], negotiation_id=negotiation_id)
    return {"ok": True, "status": "ACCEPTED", "order": order}


@api.post("/price-negotiations/{negotiation_id}/store-response")
async def respond_to_supplier_counter(
    negotiation_id: str,
    body: PriceNegotiationResponseIn,
    user: dict = Depends(require_role("retailer")),
):
    require_store_owner(user)
    store_id = store_owner_id(user)
    negotiation = await db.price_negotiations.find_one(
        {"id": negotiation_id, "store_id": store_id, "status": "COUNTERED"}, {"_id": 0},
    )
    if not negotiation:
        raise HTTPException(404, "Counter-offer not found")
    now = now_iso()
    if body.action == "REJECT":
        result = await db.price_negotiations.update_one(
            {"id": negotiation_id, "status": "COUNTERED"},
            {"$set": {"status": "REJECTED", "updated_at": now},
             "$push": {"history": {"by": "store", "action": "REJECTED", "at": now}}},
        )
        if not result.modified_count:
            raise HTTPException(409, "Counter-offer is already being handled")
        await notify(negotiation["distributor_id"], "მაღაზიამ უარყო საპასუხო შეთავაზება.",
                     "negotiation_rejected", negotiation_id=negotiation_id)
        return {"ok": True, "status": "REJECTED"}
    if body.action == "COUNTER":
        if body.counter_price is None:
            raise HTTPException(422, "counter_price is required for a counter-offer")
        result = await db.price_negotiations.update_one(
            {"id": negotiation_id, "status": "COUNTERED"},
            {"$set": {"status": "PENDING", "proposed_price": body.counter_price,
                      "comment": body.comment.strip(), "updated_at": now},
             "$push": {"history": {"by": "store", "action": "COUNTERED", "price": body.counter_price,
                                   "comment": body.comment.strip(), "at": now}}},
        )
        if not result.modified_count:
            raise HTTPException(409, "Counter-offer is already being handled")
        await notify(
            negotiation["distributor_id"],
            f"💬 მაღაზიამ ხელახლა შემოგთავაზათ ფასი პროდუქტზე {negotiation['product_name']}: "
            f"{body.counter_price:.2f} ₾.",
            "negotiation_request",
            negotiation_id=negotiation_id,
        )
        return {"ok": True, "status": "PENDING"}

    result = await db.price_negotiations.update_one(
        {"id": negotiation_id, "status": "COUNTERED"},
        {"$set": {"status": "PROCESSING", "agreed_price": negotiation["counter_price"], "updated_at": now}},
    )
    if not result.modified_count:
        raise HTTPException(409, "Counter-offer is already being handled")
    try:
        order = await _create_negotiated_order(negotiation, float(negotiation["counter_price"]))
    except Exception:
        await db.price_negotiations.update_one(
            {"id": negotiation_id, "status": "PROCESSING"}, {"$set": {"status": "COUNTERED", "updated_at": now_iso()}},
        )
        raise
    await db.price_negotiations.update_one(
        {"id": negotiation_id, "status": "PROCESSING"},
        {"$set": {"status": "ACCEPTED", "order_id": order["id"], "updated_at": now_iso()},
         "$push": {"history": {"by": "store", "action": "ACCEPTED", "price": negotiation["counter_price"], "at": now}}},
    )
    await notify(negotiation["distributor_id"], f"მაღაზია დაეთანხმა შეთავაზებას. შეიქმნა შეკვეთა №{order['order_no']}.",
                 "negotiation_accepted", order_id=order["id"], negotiation_id=negotiation_id)
    return {"ok": True, "status": "ACCEPTED", "order": order}


@api.get("/connections/partners")
async def list_partner_stores(status: Optional[str] = None, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    query = {"distributor_id": distributor_id}
    if status:
        if status.upper() not in CONNECTION_STATUSES:
            raise HTTPException(400, "Invalid status")
        query["status"] = status.upper()
    connections = await db.store_distributor_connections.find(query, {"_id": 0}).sort("updated_at", -1).to_list(2000)
    stores = {
        s["id"]: s for s in await db.users.find(
            {"id": {"$in": [c["store_id"] for c in connections]}},
            {"_id": 0, "id": 1, "name": 1, "business_name": 1, "city": 1, "email": 1, "phone": 1,
             "address": 1, "identification_number": 1},
        ).to_list(2000)
    }
    approved_store_ids = list({
        c["store_id"] for c in connections if c.get("status") == "APPROVED"
    })
    statistics = {store_id: {"order_count": 0, "outstanding_balance": moneylib.ZERO}
                  for store_id in approved_store_ids}
    custom_price_store_ids = set()
    if approved_store_ids:
        orders = await db.orders.find(
            {"supplier_id": distributor_id, "retailer_id": {"$in": approved_store_ids},
             "external_order": {"$ne": True}},
            {"_id": 0, "retailer_id": 1, "status": 1, "total": 1, "amount_paid": 1,
             "paid_at_checkout": 1, "payment_status": 1, "payment_method": 1},
        ).to_list(100000)
        for order in orders:
            store_stats = statistics.get(order.get("retailer_id"))
            if not store_stats:
                continue
            store_stats["order_count"] += 1
            if order.get("status") != "Delivered":
                continue
            if order.get("payment_method") in {"tbc", "bog"} and order.get("payment_status") != "Succeeded":
                continue
            store_stats["outstanding_balance"] += moneylib.q(order_payment_totals(order)[1])

        custom_prices = await db.custom_prices.find(
            {"distributor_id": distributor_id, "store_id": {"$in": approved_store_ids}},
            {"_id": 0, "store_id": 1},
        ).to_list(50000)
        custom_price_store_ids = {row["store_id"] for row in custom_prices if row.get("store_id")}

    return [{
        **c,
        "store": stores.get(c["store_id"], {}),
        "order_count": statistics.get(c["store_id"], {}).get("order_count", 0),
        "outstanding_balance": moneylib.as_json(
            statistics.get(c["store_id"], {}).get("outstanding_balance", moneylib.ZERO)
        ),
        "has_individual_prices": bool(c.get("discount_percent")) or c["store_id"] in custom_price_store_ids,
    } for c in connections]


@api.get("/connections/mine")
async def list_my_connections(user: dict = Depends(require_role("retailer"))):
    store_id = store_owner_id(user)
    connections = await db.store_distributor_connections.find({"store_id": store_id}, {"_id": 0}).to_list(2000)
    distributor_ids = list({connection["distributor_id"] for connection in connections if connection.get("distributor_id")})
    distributors = {
        d["id"]: d for d in await db.users.find(
            {"id": {"$in": distributor_ids}},
            {"_id": 0, "id": 1, "name": 1, "business_name": 1, "city": 1, "logo_url": 1,
             "business_sectors": 1, "servedSectors": 1, "description": 1,
             "minimum_order_enabled": 1, "minimum_order_amount": 1, "status": 1},
        ).to_list(2000)
    }
    terms_docs = await db.credit_terms.find(
        {"retailer_id": store_id, "supplier_id": {"$in": distributor_ids}}, {"_id": 0},
    ).to_list(2000) if distributor_ids else []
    terms_by_supplier = {}
    for terms in terms_docs:
        if terms["supplier_id"] in terms_by_supplier:
            raise HTTPException(409, "Consignment terms are inconsistent; contact support.")
        terms_by_supplier[terms["supplier_id"]] = terms
    catalog = {distributor_id: {"product_count": 0, "categories": set()} for distributor_id in distributor_ids}
    products_collection = getattr(db, "products", None)
    if distributor_ids and products_collection is not None:
        products = await products_collection.find(
            {"supplier_id": {"$in": distributor_ids}},
            {"_id": 0, "supplier_id": 1, "category": 1},
        ).to_list(50000)
        for product in products:
            supplier_id = product.get("supplier_id")
            if supplier_id not in catalog:
                continue
            catalog[supplier_id]["product_count"] += 1
            category = product.get("category")
            if isinstance(category, dict):
                category = category.get("name") or category.get("id")
            if isinstance(category, str) and category.strip():
                catalog[supplier_id]["categories"].add(category.strip())

    declared_categories = {}
    if distributor_ids and getattr(db, "categories", None) is not None:
        declared_categories = await _declared_category_names(distributor_ids)
    for distributor_id, distributor in distributors.items():
        distributor_catalog = catalog.get(distributor_id, {"product_count": 0, "categories": set()})
        distributor_catalog["categories"].update(declared_categories.get(distributor_id, set()))
        distributor["categories"] = sorted(distributor_catalog["categories"], key=str.casefold)
        distributor["product_count"] = distributor_catalog["product_count"]
    return [{
        **connection,
        "distributor": distributors.get(connection["distributor_id"], {}),
        "credit_terms": {
            "consignment_enabled": terms_by_supplier[connection["distributor_id"]].get(
                "consignment_enabled", True,
            ),
            "credit_limit": terms_by_supplier[connection["distributor_id"]].get("credit_limit", 0),
            "payment_due_days": terms_by_supplier[connection["distributor_id"]].get("payment_due_days", 14),
        } if connection["distributor_id"] in terms_by_supplier else None,
    } for connection in connections]


@api.get("/supplier/stores/{store_id}/pricing")
async def get_store_pricing(store_id: str, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    connection = await db.store_distributor_connections.find_one(
        {"store_id": store_id, "distributor_id": distributor_id, "status": {"$in": ["PENDING", "APPROVED"]}},
        {"_id": 0},
    )
    if not connection:
        raise HTTPException(404, "Pending or approved connection not found")
    products = await db.products.find(
        {"supplier_id": distributor_id}, {"_id": 0, "id": 1, "name": 1, "image": 1, "category": 1, "price_per_unit": 1},
    ).to_list(5000)
    custom = {
        c["product_id"]: c["custom_price"] for c in await db.custom_prices.find(
            {"store_id": store_id, "distributor_id": distributor_id}, {"_id": 0, "product_id": 1, "custom_price": 1},
        ).to_list(50000)
    }
    discount = moneylib.dec(connection.get("discount_percent") or 0)
    return {
        "discount_percent": float(discount),
        "products": [
            {**p, "custom_price": custom.get(p["id"]),
             "final_price": custom.get(p["id"]) if p["id"] in custom
             else moneylib.as_json(moneylib.q(moneylib.dec(p.get("price_per_unit") or 0) * (Decimal(100) - discount) / Decimal(100)))}
            for p in products
        ],
    }


@api.put("/supplier/stores/{store_id}/pricing")
async def save_store_pricing(store_id: str, body: StorePricingIn, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    connection = await db.store_distributor_connections.find_one(
        {"store_id": store_id, "distributor_id": distributor_id, "status": "APPROVED"}, {"_id": 0, "id": 1},
    )
    if not connection:
        raise HTTPException(404, "Approved connection not found")
    entries = {}
    for item in body.custom_prices:
        product_id = str(item.get("product_id") or "")
        price = item.get("custom_price")
        if price is not None:
            try:
                price = float(price)
            except (TypeError, ValueError):
                raise HTTPException(400, "Invalid custom price")
            if price < 0:
                raise HTTPException(400, "Custom price must be non-negative")
        entries[product_id] = price
    owned = {
        p["id"] for p in await db.products.find(
            {"id": {"$in": list(entries)}, "supplier_id": distributor_id}, {"_id": 0, "id": 1},
        ).to_list(len(entries) or 1)
    }
    if set(entries) - owned:
        raise HTTPException(400, "Products not owned by this distributor")
    now = now_iso()
    await db.store_distributor_connections.update_one(
        {"store_id": store_id, "distributor_id": distributor_id},
        {"$set": {"discount_percent": body.discount_percent, "updated_at": now}},
    )
    ops = []
    for product_id, price in entries.items():
        key = {"distributor_id": distributor_id, "store_id": store_id, "product_id": product_id}
        if price is None:
            ops.append(DeleteOne(key))
        else:
            ops.append(UpdateOne(
                key, {"$set": {"custom_price": price, "updated_at": now}, "$setOnInsert": {"id": str(uuid.uuid4())}},
                upsert=True,
            ))
    if ops:
        await db.custom_prices.bulk_write(ops)
    return {"ok": True}


@api.get("/cities")
async def list_georgian_cities():
    return GEORGIAN_CITIES


@api.get("/distributors/cities")
async def list_distributor_cities():
    suppliers = await db.users.find({"role": "supplier"}, {"_id": 0, "city": 1, "cities": 1}).to_list(1000)
    cities = {}
    for supplier in suppliers:
        for city in [*_supplier_cities(supplier), supplier.get("city", "")]:
            city = " ".join(str(city or "").split())
            if city.casefold() != "all":
                if city:
                    cities.setdefault(city.casefold(), city)
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    warehouses = await warehouse_collection.find({"active": True}, {"_id": 0, "city": 1}).to_list(3000) if warehouse_collection is not None else []
    for warehouse in warehouses:
        city = " ".join(str(warehouse.get("city") or "").split())
        if city:
            cities.setdefault(city.casefold(), city)
    return sorted(cities.values(), key=str.casefold)


@api.get("/distributors")
async def list_distributors(category: Optional[str] = None, city: Optional[str] = None,
                            cities: Optional[str] = None,
                            search: Optional[str] = None,
                            user: Optional[dict] = Depends(get_current_user)):
    allowed_categories = await _allowed_categories_for_user(user)
    entity_type = await _entity_type_for_user(user)
    retailer_city = await _retailer_city(user)
    city_filter = [retailer_city] if retailer_city else _parse_city_filter(city, cities)
    is_retailer = bool(user and user.get("role") == "retailer")
    if is_retailer and city_filter:
        city_filter = city_filter[:1]
    if is_retailer and not city_filter:
        return []
    product_query = {}
    all_category = not category or category in ("All Products", "all")
    products = await db.products.find(product_query, {"_id": 0}).to_list(5000)
    supplier_ids = list({product.get("supplier_id") for product in products if product.get("supplier_id")})
    regional_warehouse_ids = None
    if is_retailer:
        regional_warehouse_ids = await _regional_warehouses_by_supplier(supplier_ids, city_filter[0])
        products = await _apply_regional_product_stock(products, city_filter[0])
        products = [
            product for product in products
            if product.get("supplier_id") in regional_warehouse_ids
            and product.get("warehouse_id") == regional_warehouse_ids[product["supplier_id"]]
        ]
    products_by_supplier = {}
    for product in products:
        products_by_supplier.setdefault(product.get("supplier_id"), []).append(product)

    supplier_ids = [supplier_id for supplier_id in products_by_supplier if supplier_id]
    if not supplier_ids:
        return []
    declared_by_supplier = await _declared_category_names(supplier_ids)
    suppliers = await db.users.find(
        {"id": {"$in": supplier_ids}, "role": "supplier"},
        {"_id": 0, "id": 1, "name": 1, "business_name": 1, "city": 1, "cities": 1, "logo_url": 1,
         "business_sectors": 1, "servedSectors": 1, "status": 1},
    ).to_list(1000)

    query = " ".join(str(search or "").split()).casefold()
    distributors = []
    for supplier in suppliers:
        if entity_type and not _supplier_serves_entity(supplier, entity_type):
            continue
        all_supplier_products = products_by_supplier.get(supplier["id"], [])
        declared = declared_by_supplier.get(supplier["id"])
        if allowed_categories is not None:
            all_supplier_products = [p for p in all_supplier_products if _category_allowed(p.get("category", "Other"), allowed_categories)]
            if declared is not None:
                declared = {c for c in declared if _category_allowed(c, allowed_categories)}
                if not declared:
                    continue
            elif not all_supplier_products:
                continue
        # A supplier with selected categories is listed only under them; otherwise fall back to its products' categories.
        if not all_category:
            if declared is not None:
                if category not in declared:
                    continue
            elif not any(product.get("category", "Other") == category for product in all_supplier_products):
                continue
        supplier_products = all_supplier_products if all_category else [
            product for product in all_supplier_products if product.get("category", "Other") == category
        ]
        if declared is not None:
            supplier_products = [p for p in supplier_products if p.get("category", "Other") in declared]
        supplier_cities = _supplier_cities(supplier)
        warehouse_collection = getattr(db, "supplier_warehouses", None)
        if regional_warehouse_ids is None:
            has_regional_warehouse = bool(city_filter and warehouse_collection is not None and await warehouse_collection.find_one({
                "supplier_id": supplier["id"], "city_lower": {"$in": [" ".join(c.split()).casefold() for c in city_filter]}, "active": True,
            }, {"_id": 0, "id": 1}))
            if not _supplier_serves_any_city(supplier, city_filter) and not has_regional_warehouse:
                continue
        business_name = supplier.get("business_name") or supplier.get("name") or ""
        if query and query not in business_name.casefold() and not any(
            query in str(product.get("name") or "").casefold() for product in supplier_products
        ):
            continue
        distributor_cities = supplier_cities or ([supplier["city"]] if supplier.get("city") else [])
        distributors.append({
            "id": supplier["id"],
            "status": supplier.get("status", "active"),
            "business_name": business_name,
            "logo_url": supplier.get("logo_url") or None,
            "logo": supplier.get("logo_url") or None,
            "servedSectors": supplier.get("servedSectors") or supplier.get("business_sectors") or [],
            "city": supplier.get("city") or (distributor_cities[0] if distributor_cities else ""),
            "cities": distributor_cities,
            "categories": sorted(declared) if declared is not None else sorted({product.get("category", "Other") for product in all_supplier_products}),
            "product_count": len(supplier_products),
        })
    return sorted(distributors, key=lambda item: item["business_name"].casefold())

@api.post("/products")
async def create_product(
    body: ProductIn, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "inventory")
    if user.get("supplier_access_role") == "branch_manager":
        raise HTTPException(403, "Branch managers cannot create shared product records.")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    if not selected_warehouse_id and warehouse_collection is not None:
        warehouse = await warehouse_collection.find_one(
            {"supplier_id": owner_id, "active": True, "is_default": True}, {"_id": 0, "id": 1},
        )
        selected_warehouse_id = warehouse["id"] if warehouse else None
    pid = str(uuid.uuid4())
    data = body.model_dump()
    data["image"] = await product_images.externalize_data_url(data.get("image"))
    data["category"], category_id = await resolve_product_category(
        data.get("name", ""), owner_id, data.get("category"),
    )
    data["category_id"] = category_id
    data.update(complete_product_media(data))
    data["city"] = data.get("city") or user.get("city", "")
    initial_stock = data.pop("stock", 0)
    doc = {"id": pid, "supplier_id": owner_id, "supplier_name": user["business_name"],
           "warehouse_id": selected_warehouse_id, "stock": initial_stock, **data, "created_at": now_iso()}
    try:
        async with activity_transaction() as session:
            await db.products.insert_one(dict(doc), session=session)
            inventory_collection = getattr(db, "warehouse_inventory", None)
            if selected_warehouse_id and inventory_collection is not None:
                await inventory_collection.insert_one({
                    "id": str(uuid.uuid4()), "supplier_id": owner_id, "product_id": pid,
                    "warehouse_id": selected_warehouse_id, "stock": initial_stock, "updated_at": now_iso(),
                }, session=session)
            await record_account_activity(owner_id, "product_created", user["id"], pid, session=session)
    except PyMongoError as error:
        logger.exception("Could not commit product creation and activity for %s", pid)
        raise HTTPException(503, "Product creation could not be confirmed; refresh before retrying.") from error
    product_images.schedule(db, [pid])
    return clean(doc)

@api.put("/products/{pid}")
async def update_product(
    pid: str, body: ProductIn, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "inventory")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    prod = await db.products.find_one({"id": pid, "supplier_id": owner_id}, {"_id": 0})
    if not prod:
        raise HTTPException(404, "Product not found")
    if not selected_warehouse_id and warehouse_id is None and warehouse_collection is not None:
        if prod.get("warehouse_id"):
            selected_warehouse_id = await supplier_warehouse_id(user, prod["warehouse_id"])
        else:
            warehouse = await warehouse_collection.find_one(
                {"supplier_id": owner_id, "active": True, "is_default": True}, {"_id": 0, "id": 1},
            )
            selected_warehouse_id = warehouse["id"] if warehouse else None
    update_data = body.model_dump()
    update_data["image"] = await product_images.externalize_data_url(update_data.get("image"))
    stock_amount = update_data.pop("stock", 0)
    if warehouse_collection is None or (
        selected_warehouse_id is None and warehouse_id is None and not prod.get("warehouse_id")
    ):
        await set_physical_stock(owner_id, pid, None, stock_amount)
    if selected_warehouse_id:
        await set_physical_stock(owner_id, pid, selected_warehouse_id, stock_amount)
    if user.get("supplier_access_role") == "branch_manager":
        updated = dict(prod)
        updated["stock"] = stock_amount
        await record_account_activity(owner_id, "product_updated", user["id"], pid)
        return updated
    update_data["category"], category_id = await resolve_product_category(
        update_data.get("name", ""), owner_id, update_data.get("category"),
    )
    update_data["category_id"] = category_id
    update_data.update(complete_product_media(update_data, prod))
    await db.products.update_one({"id": pid, "supplier_id": owner_id}, {"$set": update_data})
    product_images.schedule(db, [pid])
    updated = await db.products.find_one({"id": pid, "supplier_id": owner_id}, {"_id": 0})
    if selected_warehouse_id:
        updated["stock"] = stock_amount
        updated["warehouse_id"] = selected_warehouse_id
    await record_account_activity(owner_id, "product_updated", user["id"], pid)
    return updated

@api.delete("/products/{pid}")
async def delete_product(pid: str, user: dict = Depends(require_role("supplier"))):
    require_supplier_permission(user, "inventory")
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can remove shared products.")
    owner_id = supplier_owner_id(user)
    async def delete(session):
        product = await db.products.find_one({"id": pid, "supplier_id": owner_id}, session=session)
        if not product:
            raise HTTPException(404, "Product not found")
        warehouse_reservation = await db.warehouse_inventory.find_one(
            {"supplier_id": owner_id, "product_id": pid, "reserved_stock": {"$gt": 0}}, session=session,
        )
        if product.get("reserved_stock", 0) or warehouse_reservation:
            raise HTTPException(409, "A product with pending reservations cannot be removed.")
        return await db.products.delete_one({"id": pid, "supplier_id": owner_id}, session=session)

    try:
        async with await client.start_session() as session:
            res = await session.with_transaction(delete)
    except PyMongoError as error:
        logger.exception("Could not confirm product deletion for %s", pid)
        raise HTTPException(503, "Product deletion could not be confirmed; retry.") from error
    if res.deleted_count == 0:
        raise HTTPException(404, "Product not found")
    await record_account_activity(owner_id, "product_deleted", user["id"], pid)
    return {"ok": True}


async def require_suppliers_with_iban(supplier_ids):
    suppliers = await db.users.find(
        {"id": {"$in": list(supplier_ids)}},
        {"_id": 0, "id": 1, "business_name": 1, "iban": 1, "bank_accounts": 1},
    ).to_list(100)
    suppliers = [_decrypt_sensitive_fields(s) for s in suppliers]
    missing = [s for s in suppliers if not (s.get("iban") or "").strip()
               and not any((account.get("iban") or "").strip() for account in s.get("bank_accounts", []))]
    if missing:
        names = ", ".join(s.get("business_name") or "distributor" for s in missing)
        raise HTTPException(
            400,
            f"Distributor bank account missing: {names} cannot receive card payments yet. "
            "Please choose another payment method.",
        )


# ---------- orders ----------
async def _post_whatsapp_alert(payload: dict) -> None:
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            response = await http.post(
                os.environ["WHATSAPP_NOTIFIER_URL"].rstrip("/") + "/notify/new-order",
                json=payload, headers={"x-notifier-secret": os.environ.get("NOTIFIER_SECRET", "")},
            )
            response.raise_for_status()
    except Exception as exc:
        logging.getLogger(__name__).error("WhatsApp alert failed for order %s: %s", payload["order"]["id"], exc)


def schedule_whatsapp_alert(order: dict, store_user: dict, supplier: Optional[dict]) -> None:
    """Best-effort notification; it never changes the stored order's success state."""
    phone = (supplier or {}).get("phone")
    if not os.environ.get("WHATSAPP_NOTIFIER_URL"):
        logging.getLogger(__name__).warning("WhatsApp alert skipped: WHATSAPP_NOTIFIER_URL is not configured")
        return
    if not phone:
        logging.getLogger(__name__).info("WhatsApp alert skipped for order %s: supplier phone is missing", order.get("id"))
        return
    payload = {
        "order": {"id": order["id"], "totalAmount": order["total"]},
        "store": {"name": store_user.get("business_name") or store_user.get("name", "")},
        "distributor": {"phone": phone},
    }
    try:
        asyncio.get_running_loop().create_task(_post_whatsapp_alert(payload))
    except RuntimeError:
        logging.getLogger(__name__).exception("Could not schedule WhatsApp alert for order %s", order.get("id"))


def _checkout_order_document(
    body, user, owner_id, sid, supplier, items, warehouse_id, branch_id, delivery_address,
    route_coordinates, checkout_id, commission,
):
    total = moneylib.as_json(moneylib.total_sum(moneylib.dec(i.unit_price) * i.quantity for i in items))
    fee = compute_fee(total, commission)
    oid = str(uuid.uuid4())
    order = {
        "id": oid, "order_no": "ORD-" + oid[:8].upper(), "source": "app", "checkout_id": checkout_id,
        "retailer_id": owner_id, "retailer_name": user["business_name"],
        "retailer_tax_id": user.get("identification_number", ""),
        "retailer_establishment": user.get("establishment_type", ""),
        "supplier_id": sid, "supplier_name": supplier["business_name"],
        "supplier_tax_id": supplier.get("identification_number", ""),
        "bank_account_snapshot": bank_account_snapshot(supplier),
        "items": [i.model_dump() for i in items], "total": total,
        "service_fee": fee, "fee_payer": commission["fee_payer"],
        "fee_type": commission["fee_type"], "fee_value": commission["fee_value"],
        "commission_rate": commission["fee_value"], "commission_gross_amount": fee,
        "fee_source": commission["fee_source"],
        "status": "Pending", "delivery_address": delivery_address,
        "route_coordinates": route_coordinates, "route_address": delivery_address,
        "commission_status": "Active", "branch_id": branch_id, "warehouse_id": warehouse_id,
        "notes": body.notes or "", "delivery_window": body.delivery_window or "",
        "payment_method": body.payment_method or "cash", "payment_reference": "",
        "payment_state": "unpaid", "amount_paid": 0,
        "paymentStatus": "UNPAID", "paidAmount": 0.0, "totalAmount": total, "balance": total,
        "payment_entries": [],
        "timeline": [{"status": "Pending", "at": now_iso()}],
        "created_at": now_iso(), "updated_at": now_iso(),
    }
    return order


def _consignment_request_key(body, owner_id, actor_id, key):
    if not key or not re.fullmatch(r"[A-Za-z0-9_\-:.]{8,128}", key):
        raise HTTPException(400, "კონსიგნაციით შეკვეთისთვის აუცილებელია სწორი Idempotency-Key.")
    fingerprint = hashlib.sha256(
        json.dumps(body.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return f"{owner_id}:{actor_id}:{key}", fingerprint


def _consignment_replay(record, fingerprint):
    if record["fingerprint"] != fingerprint:
        raise HTTPException(422, "ეს შეკვეთის გასაღები სხვა მოთხოვნისთვის უკვე გამოყენებულია.")
    return record["response"]


async def _guard_supplier_order_writes(supplier_ids, session):
    for supplier_id in sorted(set(supplier_ids)):
        result = await db.users.update_one({
            "id": supplier_id, "role": "supplier", "status": {"$ne": "suspended"},
            "billing_frozen": {"$ne": True},
        }, {"$inc": {"suspension_revision": 1}}, session=session)
        if result.matched_count != 1:
            raise HTTPException(403, "Distributor ordering is temporarily suspended.")


async def _insert_orders_with_suspension_guard(orders, reconciliation=None, stock_lines=None, notifications=None):
    async def commit(session):
        await _guard_supplier_order_writes((order["supplier_id"] for order in orders), session)
        if stock_lines is not None:
            await reserve_order_inventory(stock_lines, session)
        await db.orders.insert_many([dict(order) for order in orders], session=session)
        if reconciliation is not None:
            await db.checkout_reconciliations.insert_one(dict(reconciliation), session=session)
        pending_push = []
        for notice in notifications or []:
            notification = await notify(
                notice["supplier_id"], notice["text"], "order", order_id=notice["order_id"],
                session=session, schedule_push=False,
            )
            if notification:
                pending_push.append(notification)
        return pending_push

    try:
        async with await client.start_session() as session:
            return await session.with_transaction(commit)
    except PyMongoError as error:
        logger.exception("Could not atomically create distributor orders")
        raise HTTPException(503, "Order could not be confirmed; retry.") from error


async def _commit_consignment_checkout(body, user, owner_id, orders, stock_lines, key):
    record_id, fingerprint = _consignment_request_key(body, owner_id, user["id"], key)
    lock_ids = {
        order["supplier_id"]: hashlib.sha256(
            json.dumps([owner_id, order["supplier_id"]], ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        for order in orders
    }

    async def commit(session):
        record = await db.consignment_checkouts.find_one({"_id": record_id}, session=session)
        if record:
            return _consignment_replay(record, fingerprint), []
        await db.consignment_checkouts.insert_one(
            {"_id": record_id, "fingerprint": fingerprint, "created_at": now_iso()}, session=session,
        )
        await _guard_supplier_order_writes((order["supplier_id"] for order in orders), session)
        for order in sorted(orders, key=lambda value: value["supplier_id"]):
            sid = order["supplier_id"]
            lock = await db.consignment_locks.update_one(
                {"_id": lock_ids[sid]}, {"$inc": {"version": 1}}, session=session,
            )
            if lock.matched_count != 1:
                raise HTTPException(503, "საკრედიტო პირობების შემოწმება ვერ მოხერხდა; სცადეთ ხელახლა.")
            connections = await db.store_distributor_connections.find(
                {"store_id": owner_id, "distributor_id": sid}, {"_id": 1}, session=session,
            ).to_list(2)
            if len(connections) != 1:
                raise HTTPException(409, "კავშირის ჩანაწერები არაერთგვაროვანია; მიმართეთ ადმინისტრატორს.")
            connection = await db.store_distributor_connections.find_one_and_update(
                {"_id": connections[0]["_id"], "status": "APPROVED",
                 "order_blocked": {"$ne": True}},
                {"$inc": {"consignment_checkout_version": 1}},
                return_document=ReturnDocument.AFTER, session=session,
            )
            if not connection:
                raise HTTPException(403, "დისტრიბუტორთან კავშირი არ არის აქტიური ან შეკვეთა დაბლოკილია.")
            term_documents = await db.credit_terms.find(
                {"supplier_id": sid, "retailer_id": owner_id}, {"_id": 1}, session=session,
            ).to_list(2)
            if len(term_documents) > 1:
                raise HTTPException(409, "საკრედიტო პირობების ჩანაწერები არაერთგვაროვანია; მიმართეთ ადმინისტრატორს.")
            if not term_documents:
                raise HTTPException(409, "კონსიგნაციის პირობები დისტრიბუტორს ჯერ არ განუსაზღვრავს.")
            terms = await db.credit_terms.find_one_and_update(
                {"_id": term_documents[0]["_id"]},
                {"$inc": {"consignment_checkout_version": 1}},
                return_document=ReturnDocument.AFTER, session=session,
            )
            if not terms:
                raise HTTPException(409, "კონსიგნაციის პირობები დისტრიბუტორს ჯერ არ განუსაზღვრავს.")
            if terms.get("consignment_enabled", True) is not True:
                raise HTTPException(409, "დისტრიბუტორს ამ მაღაზიისთვის კონსიგნაცია გამორთული აქვს.")
            outstanding = await _consignment_outstanding_for_store(sid, owner_id, session=session)
            raw_limit = terms.get("credit_limit", 0)
            limit = None if raw_limit is None else moneylib.q(raw_limit)
            if limit is not None and outstanding + moneylib.q(order["total"]) > limit:
                raise HTTPException(409, "შეკვეთა აღემატება კონსიგნაციის ხელმისაწვდომ ლიმიტს.")
            for order in orders:
                if order["supplier_id"] == sid:
                    order["payment_due_days"] = terms.get("payment_due_days", 14)
        await reserve_order_inventory(stock_lines, session)
        notifications = []
        for order in orders:
            await db.orders.insert_one(dict(order), session=session)
            notification = await notify(
                order["supplier_id"],
                f"მოგივიდა ახალი შეკვეთა! №{order['order_no']} — {user['business_name']}, ჯამი: ₾{order['total']:.2f}.",
                "order", order_id=order["id"], session=session, schedule_push=False,
            )
            if notification:
                notifications.append(notification)
        response = {
            "checkout_id": orders[0]["checkout_id"],
            "orders": [hide_commission_from_store(clean(dict(order))) for order in orders],
            "paid": False, "charged": 0,
        }
        await db.consignment_checkouts.update_one(
            {"_id": record_id}, {"$set": {"response": response}}, session=session,
        )
        return response, notifications

    try:
        for lock_id in sorted(lock_ids.values()):
            try:
                await db.consignment_locks.update_one(
                    {"_id": lock_id}, {"$setOnInsert": {"version": 0}}, upsert=True,
                )
            except DuplicateKeyError:
                if not await db.consignment_locks.find_one({"_id": lock_id}, {"_id": 1}):
                    raise
        async with await client.start_session() as session:
            return await session.with_transaction(commit)
    except DuplicateKeyError:
        record = await db.consignment_checkouts.find_one({"_id": record_id})
        if record and "response" in record:
            return _consignment_replay(record, fingerprint), []
        logger.exception("Consignment checkout encountered an unexpected duplicate key")
        raise HTTPException(503, "შეკვეთის მდგომარეობა ვერ დადასტურდა. სცადეთ ხელახლა იმავე გასაღებით.")
    except PyMongoError as error:
        logger.exception("Consignment checkout transaction failed")
        raise HTTPException(503, "შეკვეთის მდგომარეობა ვერ დადასტურდა. სცადეთ ხელახლა იმავე გასაღებით.") from error


@api.post("/orders")
async def create_order(
    body: OrderIn, user: dict = Depends(require_store_permission("canManageOrders")),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    if body.payment_method in {"tbc", "bog"}:
        raise HTTPException(400, "Use the selected bank checkout endpoint for bank card payments.")
    if body.payment_method in {"online", "card"}:
        raise HTTPException(400, "Use the hosted TBC or BOG checkout endpoint for card payments.")
    supplier_ids = {i.supplier_id for i in body.items}
    owner_id = store_owner_id(user)
    if body.payment_method == "consignment":
        record_id, fingerprint = _consignment_request_key(body, owner_id, user["id"], idempotency_key)
        previous = await db.consignment_checkouts.find_one({"_id": record_id})
        if previous:
            return _consignment_replay(previous, fingerprint)
    await require_approved_distributor_connections(owner_id, supplier_ids)
    requested_product_ids = list({item.product_id for item in body.items})
    product_docs = await db.products.find(
        {"id": {"$in": requested_product_ids}}, {"_id": 0},
    ).to_list(len(requested_product_ids) or 1)
    raw_products = {product["id"]: copy.deepcopy(product) for product in product_docs}
    priced_products = {
        product["id"]: product for product in await _apply_partner_pricing(product_docs, owner_id)
    }
    canonical_items = []
    for submitted_item in body.items:
        product = priced_products.get(submitted_item.product_id)
        if not product or product.get("supplier_id") != submitted_item.supplier_id:
            raise HTTPException(409, "A product is no longer available from this distributor.")
        if not product.get("can_order"):
            raise HTTPException(403, {
                "code": "CONNECTION_REQUIRED",
                "message": "An approved distributor connection is required before ordering.",
                "distributor_ids": [submitted_item.supplier_id],
            })
        if submitted_item.quantity < int(product.get("moq", 1)):
            raise HTTPException(400, f"{product.get('name', submitted_item.name)} is below the minimum order quantity.")
        canonical_items.append(submitted_item.model_copy(update={
            "name": product.get("name", submitted_item.name),
            "image": product.get("image", submitted_item.image),
            "unit_price": store_order_unit_price(product, submitted_item.quantity),
            "list_price": store_order_list_price(product, submitted_item.quantity, raw_products[submitted_item.product_id]),
        }))
    frozen = await db.users.find({"id": {"$in": list(supplier_ids)}, "billing_frozen": True}, {"_id": 0}).to_list(100)
    if frozen:
        names = ", ".join(f.get("business_name", "supplier") for f in frozen)
        raise HTTPException(403, f"Cannot place order: {names} is temporarily frozen due to overdue commission billing.")
    settings = await get_settings()
    branch_id = await resolve_store_branch(user, body.branch_id)
    delivery_address, route_coordinates, store_city = await _store_branch_delivery_location(user, branch_id)
    grand_total_decimal = moneylib.total_sum(
        moneylib.dec(i.unit_price) * i.quantity for i in canonical_items
    )
    grand_total = moneylib.as_json(grand_total_decimal)
    await require_minimum_order_amounts(
        (i.supplier_id, i.unit_price, i.quantity) for i in canonical_items
    )
    bank_transfer = body.payment_method == "bank_transfer"
    if bank_transfer:
        await require_suppliers_with_iban(supplier_ids)
    checkout_id = str(uuid.uuid4())
    # Validate all distributors and stock before creating any order documents.
    suppliers_by_id = {}
    for sid in supplier_ids:
        supplier = await db.users.find_one({"id": sid})
        if not supplier or supplier.get("role") != "supplier":
            raise HTTPException(404, "A selected distributor was not found.")
        suppliers_by_id[sid] = supplier
    routing_address = await _store_routing_address(user, branch_id, delivery_address)
    warehouse_by_supplier = {}
    for sid in supplier_ids:
        warehouse_by_supplier[sid] = await _warehouse_for_supplier_location(
            sid, routing_address, store_city,
        )
        if (store_city and getattr(db, "supplier_warehouses", None) is not None
                and not warehouse_by_supplier[sid]):
            raise HTTPException(409, "This distributor has no active warehouse serving your store's city.")
    stock_lines = [
        {"supplier_id": i.supplier_id, "product_id": i.product_id,
         "warehouse_id": warehouse_by_supplier[i.supplier_id], "quantity": i.quantity}
        for i in canonical_items
    ]
    if body.payment_method == "consignment":
        if not canonical_items:
            raise HTTPException(400, "კალათა ცარიელია.")
        store_doc = await db.users.find_one({"id": owner_id}, {"_id": 0}) or user
        consignment_orders = [
            _checkout_order_document(
                body, user, owner_id, sid, suppliers_by_id[sid],
                [item for item in canonical_items if item.supplier_id == sid],
                warehouse_by_supplier[sid], branch_id, delivery_address, route_coordinates,
                checkout_id, resolve_commission(settings, store_doc, suppliers_by_id[sid]),
            )
            for sid in sorted(supplier_ids)
        ]
        for order in consignment_orders:
            order["inventory_state"] = "reserved"
        response, notifications = await _commit_consignment_checkout(
            body, user, owner_id, consignment_orders, stock_lines, idempotency_key,
        )
        for notification in notifications:
            web_push.schedule(db, notification)
        if notifications:
            for order in consignment_orders:
                schedule_whatsapp_alert(order, user, suppliers_by_id[order["supplier_id"]])
        return response
    created = []
    orders = []
    for sid in supplier_ids:
        items = [i for i in canonical_items if i.supplier_id == sid]
        total_decimal = moneylib.total_sum(moneylib.dec(i.unit_price) * i.quantity for i in items)
        total = moneylib.as_json(total_decimal)
        supplier = suppliers_by_id[sid]
        warehouse_id = warehouse_by_supplier[sid]
        store_doc = await db.users.find_one({"id": owner_id}, {"_id": 0}) or user
        commission = resolve_commission(settings, store_doc, supplier)
        fee = compute_fee(total, commission)
        payer = commission["fee_payer"]
        oid = str(uuid.uuid4())
        transfer_reference = await _next_payment_reference() if bank_transfer else ""
        order = {
            "id": oid, "order_no": "ORD-" + oid[:8].upper(), "source": "app", "checkout_id": checkout_id,
            "inventory_state": "reserved",
            "retailer_id": owner_id, "retailer_name": user["business_name"],
            "retailer_tax_id": user.get("identification_number", ""),
            "retailer_establishment": user.get("establishment_type", ""),
            "supplier_id": sid, "supplier_name": supplier["business_name"] if supplier else "Supplier",
            "supplier_tax_id": supplier.get("identification_number", "") if supplier else "",
            "bank_account_snapshot": bank_account_snapshot(supplier),
            "items": [i.model_dump() for i in items], "total": total,
            "service_fee": fee, "fee_payer": payer, "fee_type": commission["fee_type"], "fee_value": commission["fee_value"],
            "commission_rate": commission["fee_value"], "commission_gross_amount": fee,
            "fee_source": commission["fee_source"],
            "status": "Pending Payment" if bank_transfer else "Pending", "delivery_address": delivery_address,
            "route_coordinates": route_coordinates, "route_address": delivery_address,
            "commission_status": "Active",
            "branch_id": branch_id, "warehouse_id": warehouse_id,
            "notes": body.notes or "", "delivery_window": body.delivery_window or "",
            "payment_method": body.payment_method or "cash",
            "payment_reference": transfer_reference,
            "payment_state": "pending_payment" if bank_transfer else "unpaid",
            "amount_paid": 0,
            "paymentStatus": "UNPAID", "paidAmount": 0.0,
            "totalAmount": total, "balance": total,
            "payment_entries": [],
            "timeline": [{"status": "Pending Payment" if bank_transfer else "Pending", "at": now_iso()}],
            "created_at": now_iso(), "updated_at": now_iso(),
        }
        orders.append((order, supplier))
    notices = []
    for order, supplier in orders:
        sid = order["supplier_id"]
        oid = order["id"]
        total = order["total"]
        if bank_transfer:
            text = (f"მოგივიდა ინვოისით შეკვეთა №{order['order_no']} — {user['business_name']}, ჯამი: ₾{total:.2f}. "
                    f"დანიშნულების კოდი: {order['payment_reference']}.")
        else:
            text = f"მოგივიდა ახალი შეკვეთა! №{order['order_no']} — {user['business_name']}, ჯამი: ₾{total:.2f}."
        notices.append({"supplier_id": sid, "order_id": oid, "text": text})
    notifications = await _insert_orders_with_suspension_guard(
        [order for order, _ in orders], stock_lines=stock_lines, notifications=notices,
    )
    for notification in notifications:
        web_push.schedule(db, notification)
    for order, supplier in orders:
        schedule_whatsapp_alert(order, user, supplier)
        created.append(hide_commission_from_store(clean(order)))
    return {"checkout_id": checkout_id, "orders": created, "paid": False, "charged": 0}


def _bank_terminal_status(status: str) -> str:
    if status == "Succeeded":
        return "Succeeded"
    if status in {"Failed", "Expired", "Returned", "PartialReturned"}:
        return status
    return "Pending"


async def _apply_bank_payment_result(payment: dict, provider_payment: dict) -> str:
    gateway = payment.get("gateway", "tbc")
    pay_id = str(payment["pay_id"])
    if provider_payment.get("payId") != pay_id:
        raise HTTPException(400, "Payment reference does not match.")
    merchant_payment_id = provider_payment.get("merchantPaymentId")
    if gateway == "bog" and not merchant_payment_id:
        raise HTTPException(502, "BOG response is missing the merchant payment reference.")
    if merchant_payment_id and merchant_payment_id != payment["id"]:
        raise HTTPException(400, "Merchant payment reference does not match.")
    try:
        provider_amount = moneylib.q(provider_payment.get("amount"))
        expected_amount = moneylib.q(payment.get("amount"))
    except moneylib.MoneyError:
        raise HTTPException(502, "Bank returned an invalid payment amount.")
    if str(provider_payment.get("currency") or "").upper() != "GEL" or provider_amount != expected_amount:
        raise HTTPException(400, "Payment amount or currency does not match.")

    provider_status = str(provider_payment.get("_provider_status") or provider_payment.get("status") or "")
    final_status = _bank_terminal_status(provider_status)
    if final_status == "Pending":
        await db.bank_payments.update_one(
            {"id": payment["id"]}, {"$set": {"provider_status": provider_status, "updated_at": now_iso()}}
        )
        return "Pending"
    if payment.get("status") in {"Succeeded", "Failed", "Expired", "Returned", "PartialReturned"}:
        return payment["status"]

    should_process = False
    if payment.get("status") == "Pending":
        claimed = await db.bank_payments.update_one(
            {"id": payment["id"], "status": "Pending"},
            {"$set": {
                "status": "Processing", "final_status": final_status,
                "provider_status": provider_status, "updated_at": now_iso(),
                "processing_started_at": now_iso(),
            }},
        )
        payment = await db.bank_payments.find_one({"id": payment["id"]}, {"_id": 0})
        should_process = claimed.modified_count == 1
        if not should_process and payment.get("status") == "Processing":
            return "Pending"
    elif payment.get("status") == "Processing":
        processing_started = datetime.fromisoformat(payment["processing_started_at"])
        if datetime.now(timezone.utc) - processing_started >= timedelta(seconds=30):
            claimed = await db.bank_payments.update_one(
                {"id": payment["id"], "status": "Processing",
                 "processing_started_at": payment["processing_started_at"]},
                {"$set": {"final_status": final_status, "provider_status": provider_status,
                          "processing_started_at": now_iso()}},
            )
            should_process = claimed.modified_count == 1
            if should_process:
                payment = await db.bank_payments.find_one({"id": payment["id"]}, {"_id": 0})
    if not should_process:
        if payment.get("status") in {"Succeeded", "Failed", "Expired", "Returned", "PartialReturned"}:
            return payment["status"]
        return "Pending"
    final_status = payment["final_status"]

    is_invoice_payment = bool(payment.get("invoice_id"))
    if is_invoice_payment:
        invoice = await db.invoices.find_one({
            "id": payment["invoice_id"], "supplier_id": payment["supplier_id"],
        }, {"_id": 0})
        if not invoice:
            raise HTTPException(404, "Invoice not found for this payment.")
        if final_status == "Succeeded":
            settled = await settle_invoice_payment(
                invoice, payment["amount"], invoice.get("payment_reference") or pay_id,
                transaction_id=pay_id, currency="GEL",
                paid_via=f"{gateway}_checkout",
                extra_fields={"bank_payment_id": payment["id"], "payment_method": gateway},
                expected_invoice_payment=payment["id"],
            )
            if settled.get("bank_payment_id") != payment["id"]:
                await db.bank_payments.update_one({"id": payment["id"]}, {"$set": {
                    "status": "Rejected", "updated_at": now_iso(),
                }})
                raise HTTPException(409, "Invoice was settled by another payment attempt.")
            try:
                await log_financial_event(
                    "invoice_bank_payment_applied", {"id": "system", "name": "Bank checkout"},
                    "invoice", invoice["id"],
                    before={"status": invoice.get("status")},
                    after={"status": "paid", "paid_via": f"{gateway}_checkout",
                           "amount": payment["amount"], "currency": payment.get("currency", "GEL"),
                           "payment_id": payment["id"]},
                    status="success",
                )
            except Exception:
                logger.exception("Could not log confirmed bank invoice payment.")
        else:
            await db.invoices.update_one(
                {"id": invoice["id"], "invoice_payment_id": payment["id"]},
                {"$unset": {"invoice_payment_processing": "", "invoice_payment_id": "", "invoice_payment_started_at": ""}},
            )
        orders = []
    else:
        orders = await db.orders.find({"id": {"$in": payment.get("order_ids", [])}}, {"_id": 0}).to_list(100)

    if final_status == "Succeeded" and not is_invoice_payment:
        for order in orders:
            if is_external_order(order):
                continue
            order_total = moneylib.q(order.get("total"))
            old_paid = min(moneylib.amount_or_zero(order.get("amount_paid")), order_total)
            new_payment = moneylib.q(max(moneylib.ZERO, order_total - old_paid))
            entries = list(order.get("payment_entries", []))
            entry_id = f"{payment['id']}-{order['id']}"
            if new_payment and not any(entry.get("id") == entry_id for entry in entries):
                entries.append({
                    "id": entry_id,
                    "amount": moneylib.as_json(new_payment),
                    "method": "card",
                    "reference": pay_id,
                    "note": "Paid through bank checkout",
                    "recorded_by": "system",
                    "recorded_at": now_iso(),
                    "automatic": True,
                })
            await db.orders.update_one({"id": order["id"]}, {"$set": {
                "payment_status": "Succeeded", "paid_at_checkout": True, "payment_ref": pay_id,
                "amount_paid": moneylib.as_json(order_total), "payment_entries": entries,
                "paymentStatus": "PAID", "paidAmount": moneylib.as_json(order_total),
                "totalAmount": moneylib.as_json(order_total), "balance": moneylib.as_json(moneylib.ZERO),
                "updated_at": now_iso(),
            }})
            await notify(
                order["supplier_id"],
                f"მოგივიდა ახალი გადახდილი შეკვეთა №{order['order_no']} — "
                f"{order['retailer_name']}, ჯამი: ₾{order_total:.2f}.",
                "order", order_id=order["id"],
                notification_id=f"{gateway}-order-{payment['id']}-{order['id']}",
            )
    elif not is_invoice_payment:
        for order in orders:
            if order.get("inventory_state") == "reserved":
                async def release_failed_order(session):
                    result = await db.orders.update_one(
                        {"id": order["id"], "inventory_state": "reserved"},
                        {"$set": {"status": "Cancelled", "payment_status": final_status,
                                  "updated_at": now_iso(), "stock_released": True,
                                  "inventory_state": "released"},
                         "$push": {"timeline": {"status": "Cancelled", "at": now_iso()}}},
                        session=session,
                    )
                    if result.modified_count:
                        await finish_order_inventory(order, False, session)
                async with await client.start_session() as session:
                    await session.with_transaction(release_failed_order)
                continue
            if "inventory_state" in order:
                continue
            released = await db.orders.update_one(
                {"id": order["id"], "stock_released": {"$ne": True}}, {"$set": {
                "status": "Cancelled", "payment_status": final_status, "updated_at": now_iso(),
                "stock_released": True,
            }, "$push": {"timeline": {"status": "Cancelled", "at": now_iso()}}})
            if released.modified_count:
                for reserved in order.get("items", []):
                    await release_product_stock(
                        order.get("supplier_id"), reserved["product_id"],
                        order.get("warehouse_id"), reserved["quantity"],
                    )
    await db.bank_payments.update_one({"id": payment["id"]}, {"$set": {
        "status": final_status, "updated_at": now_iso(),
    }})
    audit_status = "success" if final_status == "Succeeded" else "error"
    await log_financial_event(
        f"bank_payment_{final_status.lower()}",
        {"id": "system", "name": "Payment gateway"}, "bank_payment", payment["id"],
        before={"status": payment.get("status", "Pending")}, after={"status": final_status},
        status=audit_status, amount=payment.get("amount"), currency=payment.get("currency", "GEL"),
        gateway=gateway,
    )
    return final_status


async def _sync_tbc_payment(payment: dict) -> str:
    tbc_credentials.set(gateway_credentials(await get_settings(), "tbc"))
    try:
        provider_payment = await get_tbc_payment(payment["pay_id"])
    except (httpx.HTTPError, TBCGatewayError) as error:
        logger.exception("Could not verify TBC payment status")
        raise HTTPException(502, "Could not verify payment with the bank. Please try again.")
    amount_data = provider_payment.get("amount")
    if isinstance(amount_data, dict):
        provider_amount = amount_data.get("total")
        provider_currency = amount_data.get("currency")
    else:
        provider_amount = amount_data
        provider_currency = provider_payment.get("currency")
    normalized_payment = {
        **provider_payment,
        "payId": provider_payment.get("payId"),
        "merchantPaymentId": provider_payment.get("merchantPaymentId"),
        "amount": provider_amount,
        "currency": provider_currency,
        "_provider_status": provider_payment.get("status"),
    }
    return await _apply_bank_payment_result(payment, normalized_payment)


async def _sync_bog_payment(payment: dict) -> str:
    bog_credentials.set(gateway_credentials(await get_settings(), "bog"))
    try:
        bog_payment = await get_bog_order(payment["pay_id"])
    except (httpx.HTTPError, BOGGatewayError):
        logger.exception("Could not verify BOG payment status")
        raise HTTPException(502, "Could not verify payment with the bank. Please try again.")
    provider_order_status = bog_payment.get("order_status")
    if not isinstance(provider_order_status, dict):
        raise HTTPException(502, "BOG returned an invalid payment status.")
    order_status = str(provider_order_status.get("key") or "")
    purchase_units = bog_payment.get("purchase_units")
    if not isinstance(purchase_units, dict):
        raise HTTPException(502, "BOG returned invalid payment details.")
    status = {
        "completed": "Succeeded",
        "rejected": "Failed",
        "refunded": "Returned",
        "refunded_partially": "PartialReturned",
    }.get(order_status, "Pending")
    try:
        amount = purchase_units.get("request_amount")
        currency = purchase_units.get("currency_code")
        normalized_payment = {
            "payId": bog_payment.get("order_id"),
            "merchantPaymentId": bog_payment.get("external_order_id"),
            "amount": amount,
            "currency": currency,
            "status": status,
            "_provider_status": order_status,
        }
    except (AttributeError, TypeError):
        raise HTTPException(502, "BOG returned an invalid payment response.")
    return await _apply_bank_payment_result(payment, normalized_payment)


def _checkout_reconciliation_identity(gateway, retailer_id, amount, orders, reserved_items):
    pending_orders = [
        {**order, "checkout_verification_required": True} for order in orders
    ]
    return {
        "gateway": gateway, "retailer_id": retailer_id, "amount": amount,
        "currency": "GEL", "order_ids": [order["id"] for order in pending_orders],
        "orders": pending_orders, "reserved_items": reserved_items,
    }


async def _record_checkout_timeout(payment_id: str, gateway: str, retailer_id: str,
                                   amount: float, orders: list, reserved_items: list) -> None:
    identity = _checkout_reconciliation_identity(gateway, retailer_id, amount, orders, reserved_items)
    pending_orders = identity["orders"]
    try:
        await db.checkout_reconciliations.update_one(
            {"_id": payment_id},
            {"$setOnInsert": {
                **identity, "status": "awaiting_bank_confirmation",
                "orders_state": "pending", "created_at": now_iso(),
            }},
            upsert=True,
        )
        stored = await db.checkout_reconciliations.find_one({"_id": payment_id})
        if not stored:
            raise HTTPException(503, f"Checkout reconciliation could not be verified. Reference: {payment_id}")
        if stored.get("status") != "awaiting_bank_confirmation" or any(
            stored.get(key) != value for key, value in identity.items()
        ):
            raise HTTPException(409, f"Checkout reconciliation conflicts with an existing record. Reference: {payment_id}")
        for order in pending_orders:
            await db.orders.update_one(
                {"_id": f"checkout:{order['id']}"},
                {"$setOnInsert": {key: value for key, value in order.items()
                                  if key != "checkout_verification_required"},
                 "$set": {"checkout_verification_required": True}},
                upsert=True,
            )
        result = await db.checkout_reconciliations.update_one(
            {"_id": payment_id, "status": "awaiting_bank_confirmation"},
            {"$set": {"orders_state": "stored", "updated_at": now_iso()}},
        )
        if result.matched_count != 1:
            raise HTTPException(409, f"Checkout reconciliation changed concurrently. Reference: {payment_id}")
    except PyMongoError as error:
        logger.exception("Could not record checkout timeout; stock remains reserved for %s", payment_id)
        raise HTTPException(
            503, f"Could not save bank verification state; stock may remain reserved. Reference: {payment_id}",
        ) from error


async def _start_bank_checkout(gateway: str, body: OrderIn, request: Request, user: dict):
    platform_settings = await get_settings()
    if platform_settings.get("payment_provider") == "stripe":
        raise HTTPException(503, "Stripe checkout is not supported yet. Select TBC or BOG in system settings.")
    credentials = gateway_credentials(platform_settings, gateway)
    (tbc_credentials if gateway == "tbc" else bog_credentials).set(credentials)
    try:
        if gateway == "tbc":
            validate_tbc_configuration()
        else:
            validate_bog_configuration()
    except (TBCGatewayError, BOGGatewayError) as error:
        raise HTTPException(503, str(error))
    frontend_url = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if not frontend_url:
        raise HTTPException(503, "Set APP_BASE_URL to enable bank checkout return URLs.")
    if not body.items or not body.delivery_address.strip():
        raise HTTPException(400, "Order items and delivery address are required.")
    branch_id = await resolve_store_branch(user, body.branch_id)
    owner_id = store_owner_id(user)
    delivery_address, route_coordinates, store_city = await _store_branch_delivery_location(user, branch_id)
    routing_address = await _store_routing_address(user, branch_id, delivery_address)
    product_ids = [item.product_id for item in body.items]
    supplier_ids = {item.supplier_id for item in body.items}
    if len(product_ids) != len(set(product_ids)):
        raise HTTPException(400, "Each product may only appear once in a checkout.")
    await require_approved_distributor_connections(owner_id, supplier_ids)

    products = {}
    order_warehouses = {}
    for item in body.items:
        product = await db.products.find_one(
            {"id": item.product_id, "supplier_id": item.supplier_id}, {"_id": 0}
        )
        if not product:
            raise HTTPException(404, "One or more products are no longer available.")
        if item.quantity < int(product.get("moq", 1)):
            raise HTTPException(400, f"{product['name']} is below the minimum order quantity.")
        if item.supplier_id not in order_warehouses:
            order_warehouses[item.supplier_id] = await _warehouse_for_supplier_location(
                item.supplier_id, routing_address, store_city,
            )
            if (store_city and getattr(db, "supplier_warehouses", None) is not None
                    and not order_warehouses[item.supplier_id]):
                raise HTTPException(409, "This distributor has no active warehouse serving your store's city.")
        warehouse_id = order_warehouses[item.supplier_id]
        available = await available_product_stock(item.supplier_id, item.product_id, warehouse_id, product.get("stock", 0))
        if available < item.quantity:
            raise HTTPException(409, f"Insufficient stock for {product['name']}.")
        products[item.product_id] = product

    raw_products = copy.deepcopy(products)
    priced_products = await _apply_partner_pricing(list(products.values()), owner_id)
    products = {
        product["id"]: {
            **product,
            "checkout_unit_price": store_order_unit_price(
                product, next(item.quantity for item in body.items if item.product_id == product["id"]),
            ),
            "checkout_list_price": store_order_list_price(
                product, next(item.quantity for item in body.items if item.product_id == product["id"]),
                raw_products[product["id"]],
            ),
        }
        for product in priced_products
    }
    await require_minimum_order_amounts(
        (item.supplier_id, products[item.product_id]["checkout_unit_price"], item.quantity)
        for item in body.items
    )
    await require_suppliers_with_iban(supplier_ids)
    frozen = await db.users.find(
        {"id": {"$in": list(supplier_ids)}, "billing_frozen": True}, {"_id": 0, "business_name": 1}
    ).to_list(100)
    if frozen:
        names = ", ".join(supplier.get("business_name", "supplier") for supplier in frozen)
        raise HTTPException(403, f"Cannot place order: {names} is temporarily frozen.")

    settings = await get_settings()
    payment_id = str(uuid.uuid4())
    order_documents = []
    store_owner = await db.users.find_one({"id": owner_id}, {"_id": 0}) or user
    for supplier_id in supplier_ids:
        order_uuid = str(uuid.uuid4())
        order_items = [item for item in body.items if item.supplier_id == supplier_id]
        supplier = await db.users.find_one({"id": supplier_id})
        normalized_items = [{
            "product_id": item.product_id, "name": products[item.product_id]["name"],
            "image": products[item.product_id].get("image", ""),
            "supplier_id": supplier_id, "quantity": item.quantity,
            "unit_price": products[item.product_id]["checkout_unit_price"],
            "list_price": products[item.product_id]["checkout_list_price"],
        } for item in order_items]
        total_decimal = moneylib.total_sum(
            moneylib.dec(item["unit_price"]) * item["quantity"] for item in normalized_items
        )
        total = moneylib.as_json(total_decimal)
        commission = resolve_commission(settings, store_owner, supplier)
        fee = compute_fee(total, commission)
        order_documents.append({
            "_id": f"checkout:{order_uuid}", "id": order_uuid,
            "order_no": "ORD-" + order_uuid[:8].upper(), "source": "app",
            "inventory_state": "reserved",
            "retailer_id": owner_id,             "retailer_name": store_owner.get("business_name", user["business_name"]),
            "retailer_tax_id": store_owner.get("identification_number", ""),
            "retailer_establishment": store_owner.get("establishment_type", ""),
            "supplier_id": supplier_id,
            "supplier_name": supplier.get("business_name", "Supplier") if supplier else "Supplier",
            "supplier_tax_id": supplier.get("identification_number", "") if supplier else "",
            "bank_account_snapshot": bank_account_snapshot(supplier),
            "items": normalized_items, "total": total, "service_fee": fee,
            "commission_rate": commission["fee_value"], "commission_gross_amount": fee,
            "commission_status": "Active",
            "fee_payer": commission["fee_payer"], "fee_type": commission["fee_type"],
            "fee_value": commission["fee_value"], "fee_source": commission["fee_source"], "status": "Pending",
            "payment_status": "Pending", "payment_method": gateway,
            "amount_paid": 0, "payment_entries": [],
            "branch_id": branch_id, "warehouse_id": order_warehouses[supplier_id],
            "delivery_address": delivery_address, "route_coordinates": route_coordinates,
            "route_address": delivery_address, "notes": body.notes or "",
            "delivery_window": body.delivery_window or "",
            "timeline": [{"status": "Pending", "at": now_iso()}],
            "created_at": now_iso(), "updated_at": now_iso(),
            f"{gateway}_payment_id": payment_id, "checkout_id": payment_id,
        })
    amount = moneylib.as_json(moneylib.total_sum(order.get("total") for order in order_documents))
    return_url = f"{frontend_url}/orders?payment_id={payment_id}&payment_gateway={gateway}"

    reserved_items = [
        {"supplier_id": item.supplier_id, "product_id": item.product_id,
         "warehouse_id": order_warehouses[item.supplier_id], "quantity": item.quantity}
        for item in body.items
    ]

    reconciliation = {
        "_id": payment_id,
        **_checkout_reconciliation_identity(gateway, owner_id, amount, order_documents, reserved_items),
        "status": "awaiting_bank_confirmation", "orders_state": "stored", "created_at": now_iso(),
    }
    await _insert_orders_with_suspension_guard(order_documents, reconciliation, reserved_items)

    try:
        if gateway == "tbc":
            pay_id, provider_response = await create_tbc_payment(
                payment_id, amount, return_url, request.client.host if request.client else ""
            )
            if provider_response.get("status") != "Created":
                raise TBCGatewayError("TBC did not create the payment.")
            approval_url = next(
                link["uri"] for link in provider_response.get("links", [])
                if link.get("rel") == "approval_url"
            )
        else:
            basket_items = [
                {
                    "product_id": item.product_id,
                    "name": products[item.product_id]["name"],
                    "quantity": item.quantity,
                    "unit_price": products[item.product_id]["checkout_unit_price"],
                }
                for item in body.items
            ]
            pay_id, provider_response = await create_bog_order(
                payment_id, amount, return_url, bog_callback_url(), basket_items
            )
            approval_url = provider_response["_links"]["redirect"]["href"]
        await db.bank_payments.insert_one({
            "id": payment_id, "pay_id": pay_id, "gateway": gateway, "retailer_id": owner_id,
            "order_ids": [order["id"] for order in order_documents],
            "reserved_items": reserved_items, "amount": amount, "currency": "GEL",
            "status": "Pending", "provider_status": "Created", "created_at": now_iso(),
            "updated_at": now_iso(),
        })
        result = await db.checkout_reconciliations.update_one(
            {"_id": payment_id, "status": "awaiting_bank_confirmation"},
            {"$set": {"status": "bank_checkout_created", "updated_at": now_iso()}},
        )
        if result.matched_count != 1:
            raise HTTPException(503, f"Checkout state could not be confirmed. Reference: {payment_id}")
        await log_financial_event(
            "bank_payment_pending", user, "bank_payment", payment_id,
            status="pending", amount=amount, currency="GEL", gateway=gateway,
        )
        return {"payment_id": payment_id, "redirect_url": approval_url}
    except httpx.TimeoutException as error:
        logger.warning("Bank checkout timed out; payment %s requires reconciliation", payment_id)
        await _record_checkout_timeout(
            payment_id, gateway, owner_id, amount, order_documents, reserved_items,
        )
        raise HTTPException(
            503, f"Bank payment status is unknown; stock is reserved pending verification. Reference: {payment_id}",
        ) from error
    except (httpx.HTTPError, TBCGatewayError, BOGGatewayError, KeyError, StopIteration) as error:
        async def cancel_checkout(session):
            for order in order_documents:
                claimed = await db.orders.delete_one(
                    {"id": order["id"], "inventory_state": "reserved"}, session=session,
                )
                if claimed.deleted_count:
                    await finish_order_inventory(order, False, session)
        async with await client.start_session() as session:
            await session.with_transaction(cancel_checkout)
        await db.bank_payments.delete_one({"id": payment_id})
        await db.checkout_reconciliations.update_one(
            {"_id": payment_id, "status": "awaiting_bank_confirmation"},
            {"$set": {"status": "checkout_failed", "updated_at": now_iso()}},
        )
        logger.exception("Could not initiate %s checkout", gateway.upper())
        raise HTTPException(502, "Could not start bank payment. Please try again.")


def _idempotent(scope: str, user: dict, key: Optional[str], payload, handler):
    return safeguards.run_idempotent(
        getattr(db, "idempotency_keys", None), f"{scope}:{user['id']}", key, payload, handler,
    )


async def _start_invoice_bank_checkout(invoice_id: str, gateway: str, request: Request, user: dict) -> dict:
    if user.get("supplier_access_role") == "branch_manager":
        raise HTTPException(403, "Platform commission invoices are available to distributor owners only.")
    supplier_id = supplier_owner_id(user)
    invoice = await db.invoices.find_one({"id": invoice_id, "supplier_id": supplier_id}, {"_id": 0})
    if not invoice:
        raise HTTPException(404, "Invoice not found.")
    if invoice.get("status") == "paid":
        raise HTTPException(409, "Invoice is already paid.")
    if effective_status(invoice) not in {"pending", "overdue"}:
        raise HTTPException(409, "Invoice is not payable in its current state.")

    settings = await get_settings()
    if settings.get("payment_provider", "tbc") != gateway:
        raise HTTPException(409, "Select the payment provider currently configured by the administrator.")
    frontend_url = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if not frontend_url:
        raise HTTPException(503, "Bank invoice payment is not configured.")
    now = datetime.now(timezone.utc)

    if invoice.get("invoice_payment_processing"):
        existing_payment = await db.bank_payments.find_one(
            {"id": invoice.get("invoice_payment_id"), "invoice_id": invoice_id}, {"_id": 0},
        )
        if existing_payment:
            payment_status = existing_payment.get("status", "Pending")
            if payment_status not in {"Succeeded", "Failed", "Expired", "Returned", "PartialReturned", "Rejected"}:
                payment_status = await (
                    _sync_tbc_payment(existing_payment) if existing_payment.get("gateway") == "tbc"
                    else _sync_bog_payment(existing_payment)
                )
                existing_payment = await db.bank_payments.find_one({"id": existing_payment["id"]}, {"_id": 0})
            if payment_status == "Succeeded":
                raise HTTPException(409, "Invoice payment has already been confirmed.")
            if payment_status not in {"Failed", "Expired", "Returned", "PartialReturned"}:
                raise HTTPException(409, "An invoice bank checkout is already active. Resume that payment or wait for its result.")
        else:
            try:
                started = datetime.fromisoformat(invoice.get("invoice_payment_started_at", ""))
            except (TypeError, ValueError):
                started = datetime.now(timezone.utc)
            if now - started < timedelta(minutes=15):
                raise HTTPException(409, "An invoice bank checkout is already being created.")
        await db.invoices.update_one(
            {"id": invoice_id, "invoice_payment_id": invoice.get("invoice_payment_id")},
            {"$unset": {"invoice_payment_processing": "", "invoice_payment_id": "", "invoice_payment_started_at": ""}},
        )
        invoice = await db.invoices.find_one({"id": invoice_id, "supplier_id": supplier_id}, {"_id": 0})

    payment_id = str(uuid.uuid4())
    claim = await db.invoices.update_one(
        {"id": invoice_id, "supplier_id": supplier_id, "status": {"$ne": "paid"},
         "invoice_payment_processing": {"$ne": True}},
        {"$set": {"invoice_payment_processing": True, "invoice_payment_id": payment_id,
                   "invoice_payment_started_at": now.isoformat()}},
    )
    if claim.modified_count != 1:
        raise HTTPException(409, "Another payment attempt is still active for this invoice.")

    payment_created = False
    try:
        credentials = gateway_credentials(settings, gateway)
        (tbc_credentials if gateway == "tbc" else bog_credentials).set(credentials)
        if gateway == "tbc":
            validate_tbc_configuration()
        else:
            validate_bog_configuration()
        amount = float(moneylib.q(invoice.get("amount")))
        return_url = (
            f"{frontend_url}/supplier/invoices?payment_id={payment_id}"
            f"&payment_gateway={gateway}&invoice_id={invoice_id}"
        )
        if gateway == "tbc":
            pay_id, response = await create_tbc_payment(
                payment_id, amount, return_url, request.client.host if request.client else "",
            )
            if response.get("status") != "Created":
                raise TBCGatewayError("TBC did not create the invoice payment.")
            redirect_url = next(
                link["uri"] for link in response.get("links", [])
                if link.get("rel") == "approval_url"
            )
        else:
            pay_id, response = await create_bog_order(
                payment_id, amount, return_url, bog_callback_url(), [{
                    "product_id": f"invoice:{invoice_id}",
                    "name": f"Commission invoice {invoice.get('invoice_no', '')}",
                    "quantity": 1, "unit_price": amount,
                }],
            )
            redirect_url = response["_links"]["redirect"]["href"]
        await db.bank_payments.insert_one({
            "id": payment_id, "pay_id": str(pay_id), "gateway": gateway,
            "supplier_id": supplier_id, "invoice_id": invoice_id,
            "amount": moneylib.as_json(amount), "currency": str(invoice.get("currency") or "GEL").upper(),
            "redirect_url": redirect_url, "status": "Pending", "provider_status": "Created",
            "created_at": now_iso(), "updated_at": now_iso(),
        })
        payment_created = True
        await log_financial_event(
            "invoice_bank_payment_pending", user, "invoice", invoice_id,
            status="pending", amount=moneylib.as_json(amount), currency="GEL", gateway=gateway,
        )
        return {"payment_id": payment_id, "gateway": gateway, "redirect_url": redirect_url}
    except (httpx.HTTPError, TBCGatewayError, BOGGatewayError, KeyError, StopIteration) as error:
        if payment_created:
            await db.bank_payments.delete_one({"id": payment_id})
        await db.invoices.update_one(
            {"id": invoice_id, "invoice_payment_id": payment_id},
            {"$unset": {"invoice_payment_processing": "", "invoice_payment_id": "", "invoice_payment_started_at": ""}},
        )
        logger.exception("Could not start %s invoice payment", gateway.upper())
        raise HTTPException(502, "Could not start invoice payment. Please try again.") from error


@api.post("/payments/tbc/checkout")
async def start_tbc_checkout(body: OrderIn, request: Request,
                             idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                             user: dict = Depends(require_store_permission("canManageOrders"))):
    return await _idempotent("tbc-checkout", user, idempotency_key, body.model_dump(mode="json"),
                             lambda: _start_bank_checkout("tbc", body, request, user))


@api.post("/payments/bog/checkout")
async def start_bog_checkout(body: OrderIn, request: Request,
                             idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                             user: dict = Depends(require_store_permission("canManageOrders"))):
    return await _idempotent("bog-checkout", user, idempotency_key, body.model_dump(mode="json"),
                             lambda: _start_bank_checkout("bog", body, request, user))


@api.post("/payments/tbc/callback")
async def tbc_payment_callback(request: Request):
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid bank callback payload.")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid bank callback payload.")
    pay_id = payload.get("PaymentId") or payload.get("paymentId") or payload.get("payId")
    if not isinstance(pay_id, str) or not pay_id:
        raise HTTPException(400, "Payment ID is required.")
    payment = await db.bank_payments.find_one({"pay_id": pay_id}, {"_id": 0})
    if not payment:
        raise HTTPException(404, "Payment not found.")
    status = await _sync_tbc_payment(payment)
    return {"ok": True, "status": status}


@api.post("/payments/bog/callback")
async def bog_payment_callback(request: Request):
    raw_body = await request.body()
    signature = request.headers.get("Callback-Signature", "")
    try:
        if not signature or not verify_callback_signature(raw_body, signature):
            raise HTTPException(401, "Invalid BOG callback signature.")
    except BOGGatewayError as error:
        logger.exception("Could not validate BOG callback")
        raise HTTPException(503, str(error))
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "Invalid bank callback payload.")
    if not isinstance(payload, dict) or not isinstance(payload.get("body"), dict):
        raise HTTPException(400, "Invalid bank callback payload.")
    pay_id = payload["body"].get("order_id")
    if not isinstance(pay_id, str) or not pay_id:
        raise HTTPException(400, "Payment ID is required.")
    payment = await db.bank_payments.find_one(
        {"pay_id": pay_id, "gateway": "bog"}, {"_id": 0}
    )
    if not payment:
        raise HTTPException(404, "Payment not found.")
    status = await _sync_bog_payment(payment)
    return {"ok": True, "status": status}


@api.get("/payments/tbc/{payment_id}")
async def get_tbc_checkout_status(payment_id: str, user: dict = Depends(get_current_user)):
    payment = await db.bank_payments.find_one(
        {"id": payment_id, "gateway": "tbc"}, {"_id": 0}
    )
    if not payment:
        raise HTTPException(404, "Payment not found.")
    if payment.get("invoice_id"):
        if (user.get("role") != "supplier" or user.get("supplier_access_role") == "branch_manager"
                or supplier_owner_id(user) != payment.get("supplier_id")):
            raise HTTPException(404, "Payment not found.")
    else:
        if user.get("role") != "retailer" or store_owner_id(user) != payment.get("retailer_id"):
            raise HTTPException(404, "Payment not found.")
        assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
        if assigned_branch_id and not await db.orders.find_one({
            "id": {"$in": payment.get("order_ids", [])}, "branch_id": assigned_branch_id,
        }, {"_id": 1}):
            raise HTTPException(404, "Payment not found.")
    status = payment["status"]
    if status not in {"Succeeded", "Failed", "Expired", "Returned", "PartialReturned"}:
        status = await _sync_tbc_payment(payment)
    return {"payment_id": payment_id, "status": status,
            "invoice_id": payment.get("invoice_id"), "order_ids": payment.get("order_ids", [])}


@api.get("/payments/bog/{payment_id}")
async def get_bog_checkout_status(payment_id: str, user: dict = Depends(get_current_user)):
    payment = await db.bank_payments.find_one(
        {"id": payment_id, "gateway": "bog"}, {"_id": 0}
    )
    if not payment:
        raise HTTPException(404, "Payment not found.")
    if payment.get("invoice_id"):
        if (user.get("role") != "supplier" or user.get("supplier_access_role") == "branch_manager"
                or supplier_owner_id(user) != payment.get("supplier_id")):
            raise HTTPException(404, "Payment not found.")
    else:
        if user.get("role") != "retailer" or store_owner_id(user) != payment.get("retailer_id"):
            raise HTTPException(404, "Payment not found.")
        assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
        if assigned_branch_id and not await db.orders.find_one({
            "id": {"$in": payment.get("order_ids", [])}, "branch_id": assigned_branch_id,
        }, {"_id": 1}):
            raise HTTPException(404, "Payment not found.")
    if payment["status"] not in {"Succeeded", "Failed", "Expired", "Returned", "PartialReturned"}:
        status = await _sync_bog_payment(payment)
    else:
        status = payment["status"]
        return {"payment_id": payment_id, "status": status,
            "invoice_id": payment.get("invoice_id"), "order_ids": payment.get("order_ids", [])}


def _page(limit: Optional[int], offset: int, default_limit: int) -> tuple:
    size = default_limit if limit is None else max(1, min(int(limit), 1000))
    return size, max(0, int(offset))


async def _prepare_order_list(docs: list, user: dict) -> list:
    for order in docs:
        order.setdefault("payment_method", "cash")
        order.setdefault("amount_paid", order.get("total", 0) if order.get("paid_at_checkout") or order.get("payment_status") == "Succeeded" else 0)
        order.setdefault("payment_entries", [])
        order.update(order_payment_fields(order))
        order["lifecycle_status"] = lifecycle_status(order)
    if user["role"] == "retailer":
        docs = [hide_commission_from_store(order) for order in docs]
    else:
        for order in docs:
            if not is_external_order(order):
                try:
                    order["commission_breakdown"] = commission_breakdown(order)
                except moneylib.MoneyError:
                    logger.warning("Order %s has an invalid amount; commission breakdown omitted", order.get("id"))
    return await _attach_supplier_logos(docs)


@api.get("/admin/order-filter-options")
async def admin_order_filter_options(user: dict = Depends(require_role("admin"))):
    async def options(id_field, name_field):
        pipeline = [
            {"$match": {id_field: {"$nin": [None, ""]}}},
            {"$sort": {"created_at": -1}},
            {"$group": {"_id": f"${id_field}", "name": {"$first": f"${name_field}"}}},
            {"$sort": {"name": 1, "_id": 1}},
        ]
        rows = await db.orders.aggregate(pipeline).to_list(None)
        return [{"id": row["_id"], "name": row.get("name") or row["_id"]} for row in rows]

    return {"suppliers": await options("supplier_id", "supplier_name"),
            "retailers": await options("retailer_id", "retailer_name")}


@api.get("/admin/orders")
async def admin_filtered_orders(
    search: str = "", search_statuses: str = "", status: str = "",
    payment: str = "", supplier_id: str = "", retailer_id: str = "",
    date_from: Optional[date] = None, date_to: Optional[date] = None,
    order_id: str = "", limit: int = 50, offset: int = 0,
    user: dict = Depends(require_role("admin")),
):
    statuses = {"Pending Payment", "Pending", "Processing", "In Transit", "Delivered", "Cancelled"}
    if status and status not in statuses:
        raise HTTPException(422, "Invalid order status.")
    if payment and payment not in {"paid", "unpaid", "partial"}:
        raise HTTPException(422, "Invalid payment status.")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Start date must not be after end date.")
    if date_to == date.max:
        raise HTTPException(422, "End date is out of range.")

    clauses = []
    search = search.strip()
    if search:
        pattern = re.escape(search)
        regex = {"$regex": pattern, "$options": "i"}
        users = await db.users.find(
            {"$or": [{field: regex} for field in ("name", "business_name", "phone")]},
            {"_id": 0, "id": 1},
        ).to_list(None)
        ids = [row["id"] for row in users if row.get("id")]
        search_clauses = [{field: regex} for field in (
            "order_no", "retailer_name", "supplier_name", "customer_name", "customer_phone", "status",
        )]
        if ids:
            search_clauses.extend([{"retailer_id": {"$in": ids}}, {"supplier_id": {"$in": ids}}])
        matched_statuses = [value for value in search_statuses.split(",") if value in statuses]
        if matched_statuses:
            search_clauses.append({"status": {"$in": matched_statuses}})
        clauses.append({"$or": search_clauses})
    for field, value in (("status", status), ("supplier_id", supplier_id),
                         ("retailer_id", retailer_id), ("id", order_id)):
        if value:
            clauses.append({field: value})
    if date_from or date_to:
        bounds = {}
        tz = ZoneInfo("Asia/Tbilisi")
        if date_from:
            bounds["$gte"] = datetime.combine(date_from, datetime.min.time(), tz).astimezone(timezone.utc).isoformat()
        if date_to:
            bounds["$lt"] = datetime.combine(date_to + timedelta(days=1), datetime.min.time(), tz).astimezone(timezone.utc).isoformat()
        clauses.append({"created_at": bounds})
    if payment:
        # Match order_payment_fields, including old orders without amount_paid.
        total = {"$floor": {"$add": [{"$multiply": [{"$ifNull": ["$total", 0]}, 100]}, 0.5]}}
        paid = {"$floor": {"$add": [{"$multiply": [{"$ifNull": ["$amount_paid", 0]}, 100]}, 0.5]}}
        implicit_paid = {"$and": [
            {"amount_paid": {"$exists": False}},
            {"$or": [{"paid_at_checkout": True}, {"payment_status": "Succeeded"}]},
        ]}
        explicit = {"amount_paid": {"$exists": True}}
        positive_total = {"$expr": {"$gt": [total, 0]}}
        if payment == "paid":
            clauses.append({"$and": [positive_total, {"$or": [
                implicit_paid, {"$and": [explicit, {"$expr": {"$gte": [paid, total]}}]},
            ]}]})
        elif payment == "partial":
            clauses.append({"$and": [explicit, positive_total,
                                      {"$expr": {"$gt": [paid, 0]}},
                                      {"$expr": {"$lt": [paid, total]}}]})
        else:
            clauses.append({"$or": [
                {"$expr": {"$lte": [total, 0]}},
                {"$and": [explicit, {"$expr": {"$lte": [paid, 0]}}]},
                {"$and": [{"amount_paid": {"$exists": False}},
                           {"paid_at_checkout": {"$ne": True}}, {"payment_status": {"$ne": "Succeeded"}}]},
            ]})
    query = {"$and": clauses} if clauses else {}
    size, skip = _page(limit, offset, 50)
    count = await db.orders.count_documents(query)
    docs = await db.orders.find(query, {"_id": 0}).sort(
        [("created_at", -1), ("id", -1)]
    ).skip(skip).limit(size).to_list(size)
    return {"orders": await _prepare_order_list(docs, user), "total": count}


@api.get("/orders")
async def list_orders(
    response: Response,
    branch_id: Optional[str] = None, warehouse_id: Optional[str] = None,
    cities: Optional[str] = None,
    limit: Optional[int] = None, offset: int = 0, status: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    if user["role"] == "retailer":
        q = {"retailer_id": store_owner_id(user)}
    elif user["role"] == "supplier":
        require_supplier_permission(user, "orders")
        q = {"supplier_id": supplier_owner_id(user), "$or": [
            {"payment_method": {"$nin": ["tbc", "bog"]}}, {"payment_status": "Succeeded"},
        ]}
        selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
        if selected_warehouse_id:
            q["warehouse_id"] = selected_warehouse_id
    else:
        q = {}
    if user["role"] == "retailer":
        selected_branch = await resolve_store_branch(user, branch_id)
        q["branch_id"] = selected_branch
    if status == "active":
        q["status"] = {"$in": ["Pending", "Processing", "In Transit"]}
    elif status == "routeable":
        q["status"] = {"$in": ["Processing", "In Transit"]}
    elif status in {"completed", "delivered"}:
        q["status"] = "Delivered"
    elif status and status != "All":
        q["status"] = status
    city_filter = _parse_city_filter(None, cities)
    if city_filter:
        city_regex = "|".join(re.escape(c) for c in city_filter)
        q["$and"] = [*q.get("$and", []), {"delivery_address": {"$regex": city_regex, "$options": "i"}}]
    size, skip = _page(limit, offset, 500)
    response.headers["X-Total-Count"] = str(await db.orders.count_documents(q))
    docs = await db.orders.find(q, {"_id": 0}).sort("created_at", -1).skip(skip).limit(size).to_list(size)
    return await _prepare_order_list(docs, user)


@api.get("/store/purchase-orders")
async def list_store_purchase_orders(
    response: Response, branch_id: Optional[str] = None,
    limit: Optional[int] = None, offset: int = 0,
    user: dict = Depends(require_store_permission("canViewFinancials")),
):
    owner_id = store_owner_id(user)
    is_owner = user.get("store_access_role", "global_admin") == "global_admin"
    if not is_owner and not user.get("assigned_branch_id"):
        raise HTTPException(403, "Store staff do not have an assigned branch.")
    query = {"retailer_id": owner_id}
    if branch_id or not is_owner:
        query["branch_id"] = await resolve_store_branch(user, branch_id)
    size, skip = _page(limit, offset, 500)
    response.headers["X-Total-Count"] = str(await db.orders.count_documents(query))
    orders = await db.orders.find(query, {"_id": 0}).sort([("created_at", -1), ("id", -1)]).skip(skip).limit(size).to_list(size)
    supplier_ids = list({order.get("supplier_id") for order in orders if order.get("supplier_id")})
    terms = await db.credit_terms.find(
        {"retailer_id": owner_id, "supplier_id": {"$in": supplier_ids}}, {"_id": 0},
    ).to_list(len(supplier_ids)) if supplier_ids else []
    terms_by_supplier = {term["supplier_id"]: term for term in terms}
    return [hide_commission_from_store(finance_order_view(order, terms_by_supplier.get(order.get("supplier_id")))) for order in orders]


@api.get("/store/branches")
async def list_store_branches(user: dict = Depends(require_role("retailer"))):
    owner_id = store_owner_id(user)
    query = {"retailer_id": owner_id}
    if user.get("store_access_role", "global_admin") != "global_admin":
        query["id"] = user.get("assigned_branch_id")
    branches = await db.store_branches.find(query, {"_id": 0}).sort("created_at", 1).to_list(500)
    if branches:
        return branches
    if user.get("store_access_role", "global_admin") != "global_admin":
        return []
    owner = await db.users.find_one({"id": owner_id}, {"_id": 0}) or user
    return [{
        "id": owner.get("default_branch_id") or owner_id,
        "retailer_id": owner_id,
        "name": owner.get("business_name") or owner.get("name") or "Main branch",
        "address": owner.get("address") or "",
        "phone": owner.get("phone") or "",
        "is_default": True,
        "active": True,
    }]


@api.get("/store/staff")
async def list_store_staff(user: dict = Depends(require_role("retailer"))):
    require_store_owner(user)
    staff = await db.users.find(
        {"retailer_id": store_owner_id(user), "role": "retailer"},
        {"_id": 0, "password_hash": 0, "card_token": 0},
    ).sort("created_at", 1).to_list(1000)
    return [{
        "id": member["id"], "name": member.get("name", ""),
        "email": member.get("email", ""), "branch_id": member.get("assigned_branch_id", ""),
        "role": member.get("store_access_role", "staff"),
        "branch_role": member.get("branch_role", "Staff"),
        "active": member.get("active", True),
        "permissions": effective_store_permissions(member),
    } for member in staff]


@api.post("/store/staff")
async def create_store_staff(body: StoreStaffIn, user: dict = Depends(require_role("retailer"))):
    require_store_owner(user)
    owner_id = store_owner_id(user)
    branch = await db.store_branches.find_one({
        "id": body.branch_id, "retailer_id": owner_id, "active": True,
    }, {"_id": 0})
    if not branch:
        raise HTTPException(404, "Active store branch not found.")
    email = body.email.lower()
    if await db.users.find_one({"email": email}, {"_id": 1}):
        raise HTTPException(400, "Email already registered.")
    owner = await db.users.find_one({"id": owner_id}, {"_id": 0, "password_hash": 0})
    if not owner:
        raise HTTPException(404, "Store owner not found.")
    temporary_password = secrets.token_urlsafe(12)
    role_name = "Branch Manager" if body.role == "branch_manager" else "Staff"
    permissions = body.permissions or default_store_permissions(body.role)
    member = {
        "id": str(uuid.uuid4()), "email": email,
        "password_hash": hash_password(temporary_password),
        "name": body.name, "role": "retailer", "retailer_id": owner_id,
        "store_access_role": body.role, "branch_role": role_name, "permissions": permissions,
        "assigned_branch_id": body.branch_id, "business_name": owner.get("business_name") or owner.get("name", ""),
        "address": branch.get("address") or "", "phone": branch.get("phone") or owner.get("phone", ""),
        "identification_number": owner.get("identification_number", ""),
        "establishment_type": owner.get("establishment_type", ""),
        "status": "active", "active": True, "email_verified": False,
        "must_change_password": True, "created_at": now_iso(),
    }
    await db.users.insert_one(member)
    await _ensure_admin_contacts(member["id"])
    return {
        "id": member["id"], "name": member["name"], "email": member["email"],
        "branch_id": body.branch_id, "role": body.role, "branch_role": role_name,
        "active": True, "permissions": permissions, "temporary_password": temporary_password,
    }


@api.put("/store/staff/{staff_id}")
async def update_store_staff(
    staff_id: str, body: StoreStaffStatusIn, user: dict = Depends(require_role("retailer")),
):
    require_store_owner(user)
    updates = {}
    if body.active is not None:
        updates["active"] = body.active
    if body.permissions is not None:
        updates["permissions"] = body.permissions
    if body.role is not None:
        updates["store_access_role"] = body.role
        updates["branch_role"] = "Branch Manager" if body.role == "branch_manager" else "Staff"
    if body.branch_id is not None:
        branch = await db.store_branches.find_one({
            "id": body.branch_id, "retailer_id": store_owner_id(user), "active": True,
        }, {"_id": 0})
        if not branch:
            raise HTTPException(404, "Active store branch not found.")
        updates["assigned_branch_id"] = body.branch_id
    if not updates:
        raise HTTPException(400, "Nothing to update.")
    result = await db.users.update_one({
        "id": staff_id, "retailer_id": store_owner_id(user), "role": "retailer",
    }, {"$set": {**updates, "updated_at": now_iso()}})
    if result.matched_count == 0:
        raise HTTPException(404, "Store staff member not found.")
    return {"id": staff_id, **updates}


@api.post("/store/branches")
async def create_store_branch(body: StoreBranchIn, user: dict = Depends(require_role("retailer"))):
    require_store_owner(user)
    owner_id = store_owner_id(user)
    branch_id = str(uuid.uuid4())
    now = now_iso()
    branch = {
        "id": branch_id, "retailer_id": owner_id, **body.model_dump(),
        "is_default": False, "created_at": now, "updated_at": now,
    }
    coordinates = _saved_route_coordinates(body.model_dump())
    if coordinates:
        branch["route_coordinates"] = coordinates
    await db.store_branches.insert_one(dict(branch))
    return branch


@api.put("/store/branches/{branch_id}")
async def update_store_branch(
    branch_id: str,
    body: StoreBranchIn,
    user: dict = Depends(require_role("retailer")),
):
    require_store_owner(user)
    owner_id = store_owner_id(user)
    branch = await db.store_branches.find_one(
        {"id": branch_id, "retailer_id": owner_id}, {"_id": 0},
    )
    if not branch:
        if branch_id != owner_id:
            raise HTTPException(404, "Branch not found.")
        owner = await db.users.find_one({"id": owner_id}, {"_id": 0}) or user
        branch = {
            "id": owner_id, "retailer_id": owner_id,
            "name": owner.get("business_name") or owner.get("name") or "Main branch",
            "address": owner.get("address") or "", "phone": owner.get("phone") or "",
            "city": owner.get("city") or "", "active": True, "is_default": True,
        }
        await db.store_branches.update_one(
            {"id": owner_id, "retailer_id": owner_id}, {"$setOnInsert": branch}, upsert=True,
        )
    if branch.get("is_default") and not body.active:
        raise HTTPException(409, "The default branch must remain active.")
    updated = {**body.model_dump(exclude_none=True), "updated_at": now_iso()}
    coordinates = _saved_route_coordinates(body.model_dump())
    invalidate_coordinates = (
        body.address != (branch.get("address") or "")
        or "city" in body.model_fields_set and body.city != (branch.get("city") or "")
    )
    if coordinates:
        updated["route_coordinates"] = coordinates
    elif invalidate_coordinates:
        updated.pop("lat", None)
        updated.pop("lng", None)
    branch_update = {"$set": updated}
    if not coordinates and invalidate_coordinates:
        branch_update["$unset"] = {"lat": "", "lng": "", "route_coordinates": ""}
    await db.store_branches.update_one({"id": branch_id, "retailer_id": owner_id}, branch_update)
    if branch.get("is_default"):
        owner_updates = {key: updated[key] for key in ("address", "phone", "city", "lat", "lng", "route_coordinates") if key in updated}
        user_update = {"$set": owner_updates}
        if not coordinates and invalidate_coordinates:
            user_update["$unset"] = {"lat": "", "lng": "", "route_coordinates": ""}
        await db.users.update_one({"id": owner_id}, user_update)
    return {**branch, **updated}


@api.delete("/store/branches/{branch_id}")
async def delete_store_branch(branch_id: str, user: dict = Depends(require_role("retailer"))):
    require_store_owner(user)
    owner_id = store_owner_id(user)
    branch = await db.store_branches.find_one(
        {"id": branch_id, "retailer_id": owner_id}, {"_id": 0},
    )
    if not branch:
        raise HTTPException(404, "Branch not found.")
    if branch.get("is_default"):
        raise HTTPException(409, "The default branch cannot be deleted.")
    debt, open_orders = await outstanding_debt({"retailer_id": owner_id, "branch_id": branch_id})
    if debt > 0:
        await log_financial_event(
            "branch_delete_blocked", user, "branch", branch_id,
            before={"debt": debt, "open_orders": open_orders},
        )
        raise HTTPException(
            409,
            f"ფილიალის წაშლა შეუძლებელია, რადგან მასზე ფიქსირდება დავალიანება/ნისია (₾{debt:.2f}, "
            f"{open_orders} შეკვეთა). წაშლა დაშვებულია მხოლოდ დავალიანების სრულად დაფარვის შემდეგ.",
        )
    if await db.orders.find_one({"retailer_id": owner_id, "branch_id": branch_id}, {"_id": 1}):
        raise HTTPException(409, "Branches with order history cannot be deleted. Mark the branch inactive instead.")
    await db.store_branches.delete_one({"id": branch_id, "retailer_id": owner_id})
    return {"ok": True}


@api.get("/store/analytics")
async def store_analytics(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user: dict = Depends(require_store_permission("canViewFinancials")),
):
    selected_range = _analytics_date_range(date_from, date_to)
    owner_id = store_owner_id(user)
    branches = await db.store_branches.find(
        {"retailer_id": owner_id}, {"_id": 0},
    ).sort("created_at", 1).to_list(500)
    if not branches:
        branches = await list_store_branches(user)
    all_orders = await db.orders.find(
        {"retailer_id": owner_id, "external_order": {"$ne": True}, "status": "Delivered"},
        {"_id": 0, "branch_id": 1, "items": 1, "id": 1},
    ).to_list(10000)
    sales_query = {"retailer_id": owner_id, **_analytics_date_query("sold_at", selected_range)}
    expense_query = {"retailer_id": owner_id, **_analytics_date_query("expense_date", selected_range)}
    sales = await db.pos_sales.find(sales_query, {"_id": 0}).to_list(50000)
    expenses = await db.store_expenses.find(expense_query, {"_id": 0}).to_list(50000)
    purchase_costs = {}
    for order in all_orders:
        branch_id = order.get("branch_id") or user.get("default_branch_id")
        for item in order.get("items", []):
            product_id = item.get("product_id")
            if not product_id:
                continue
            cost = moneylib.q(item.get("unit_price", 0) or 0)
            quantity = moneylib.dec(item.get("quantity", 0) or 0)
            stats = purchase_costs.setdefault((branch_id, product_id), [moneylib.ZERO, Decimal(0)])
            stats[0] += moneylib.q(cost * quantity)
            stats[1] += quantity
    branch_results = []
    for branch in branches:
        branch_id = branch["id"]
        totals = {"revenue": moneylib.ZERO, "cost": moneylib.ZERO, "units": Decimal(0)}
        products = {}
        for sale in sales:
            if sale.get("branch_id") != branch_id:
                continue
            for line in sale.get("items", []):
                quantity = moneylib.dec(line.get("quantity", 0) or 0)
                revenue = moneylib.q(quantity * moneylib.q(line.get("retail_price", 0) or 0))
                cost = moneylib.q(quantity * moneylib.q(line.get("unit_cost", 0) or 0))
                totals["revenue"] += revenue
                totals["cost"] += cost
                totals["units"] += quantity
                item_id = line.get("product_id") or line.get("sku") or line.get("product_name")
                entry = products.setdefault(item_id, {
                    "product_id": line.get("product_id"),
                    "product_name": line.get("product_name") or line.get("sku") or line.get("product_id") or "",
                    "quantity_sold": Decimal(0), "revenue": moneylib.ZERO, "net_profit": moneylib.ZERO,
                })
                entry["quantity_sold"] += quantity
                entry["revenue"] += revenue
                entry["net_profit"] += revenue - cost
        revenue_decimal = moneylib.q(totals["revenue"])
        cost_decimal = moneylib.q(totals["cost"])
        expenses_decimal = moneylib.total_sum(
            expense.get("amount", 0) or 0 for expense in expenses if expense.get("branch_id") == branch_id
        )
        gross_profit_decimal = moneylib.q(revenue_decimal - cost_decimal)
        net_profit_decimal = moneylib.q(gross_profit_decimal - expenses_decimal)
        revenue = moneylib.as_json(revenue_decimal)
        branch_expenses = moneylib.as_json(expenses_decimal)
        gross_profit = moneylib.as_json(gross_profit_decimal)
        net_profit = moneylib.as_json(net_profit_decimal)
        operating_margin = moneylib.divide(net_profit_decimal * Decimal(100), revenue_decimal)
        branch_results.append({
            **branch,
            "revenue": revenue,
            "cost_of_goods": moneylib.as_json(cost_decimal),
            "gross_profit": gross_profit,
            "operating_expenses": branch_expenses,
            "net_profit": net_profit,
            "operating_margin": moneylib.as_json(operating_margin) if operating_margin is not None else 0,
            "units_sold": moneylib.as_json(moneylib.q(totals["units"])),
            "top_products": sorted(
                ({**product, "quantity_sold": moneylib.as_json(moneylib.q(product["quantity_sold"])),
                  "revenue": moneylib.as_json(moneylib.q(product["revenue"])),
                  "net_profit": moneylib.as_json(moneylib.q(product["net_profit"]))}
                 for product in products.values()),
                key=lambda product: product["quantity_sold"], reverse=True,
            )[:10],
        })
    ranked = sorted(branch_results, key=lambda branch: (branch["net_profit"], branch["revenue"]), reverse=True)
    demand = []
    for branch in branch_results:
        for product in branch["top_products"][:5]:
            peers = [
                other_product["quantity_sold"]
                for other in branch_results if other["id"] != branch["id"]
                for other_product in other["top_products"]
                if product["product_id"] and other_product.get("product_id") == product["product_id"]
            ]
            if peers and product["quantity_sold"] > max(peers) * 1.25:
                demand.append({
                    "branch_id": branch["id"],
                    "branch_name": branch["name"],
                    "product_id": product["product_id"],
                    "product_name": product["product_name"],
                    "recommendation": "higher_demand",
                })
            elif peers and product["quantity_sold"] < min(peers) * 0.75:
                demand.append({
                    "branch_id": branch["id"],
                    "branch_name": branch["name"],
                    "product_id": product["product_id"],
                    "product_name": product["product_name"],
                    "recommendation": "lower_demand",
                })
    cross_branch_benchmarks = {}
    purchased_product_ids = list({product_id for _branch_id, product_id in purchase_costs})
    all_sales = await db.pos_sales.find(
        {"items.product_id": {"$in": purchased_product_ids}}, {"_id": 0},
    ).to_list(100000) if purchased_product_ids else []
    for sale in all_sales:
        for line in sale.get("items", []):
            product_id = line.get("product_id")
            retailer_id = sale.get("retailer_id")
            if not product_id or retailer_id == owner_id:
                continue
            benchmark = cross_branch_benchmarks.setdefault(product_id, {"retailers": set(), "prices": []})
            benchmark["retailers"].add(retailer_id)
            benchmark["prices"].append(moneylib.q(line.get("retail_price", 0) or 0))
    safe_benchmarks = {
        product_id: {
            "retailer_count": len(value["retailers"]),
            "median_retail_price": moneylib.as_json(_pricing_median(value["prices"])),
        }
        for product_id, value in cross_branch_benchmarks.items()
        if len(value["retailers"]) >= 3 and value["prices"]
    }
    return {
        "branches": branch_results,
        "leaderboard": [{"branch_id": branch["id"], "branch_name": branch["name"], "revenue": branch["revenue"], "net_profit": branch["net_profit"], "operating_margin": branch["operating_margin"]} for branch in ranked],
        "demand_recommendations": demand[:50],
        "market_benchmarks": safe_benchmarks,
        "purchase_cost_coverage": {
            "branches_with_delivered_orders": len({branch_id for branch_id, _product_id in purchase_costs}),
        },
    }


@api.get("/store/branch-expenses")
async def list_store_expenses(branch_id: Optional[str] = None, user: dict = Depends(require_store_permission("canViewFinancials"))):
    owner_id = store_owner_id(user)
    query = {"retailer_id": owner_id}
    if branch_id:
        branch = await db.store_branches.find_one({"id": branch_id, "retailer_id": owner_id}, {"_id": 1})
        if not branch:
            raise HTTPException(404, "Branch not found.")
        query["branch_id"] = branch_id
    return await db.store_expenses.find(query, {"_id": 0}).sort("expense_date", -1).to_list(2000)


@api.post("/store/branch-expenses")
async def create_store_expense(body: StoreExpenseIn, user: dict = Depends(require_store_permission("canViewFinancials"))):
    owner_id = store_owner_id(user)
    branch = await db.store_branches.find_one(
        {"id": body.branch_id, "retailer_id": owner_id, "active": True}, {"_id": 0, "id": 1},
    )
    if not branch:
        raise HTTPException(404, "Active store branch not found.")
    expense_date = body.expense_date
    if expense_date.tzinfo is None:
        expense_date = expense_date.replace(tzinfo=timezone.utc)
    expense_date = expense_date.astimezone(timezone.utc)
    expense = {
        "id": str(uuid.uuid4()),
        "retailer_id": owner_id,
        **body.model_dump(exclude={"expense_date"}),
        "category": body.category.strip(),
        "note": body.note.strip(),
        "amount": moneylib.as_json(moneylib.q(body.amount)),
        "expense_date": expense_date.isoformat(),
        "created_at": now_iso(),
    }
    await db.store_expenses.insert_one(dict(expense))
    return expense


@api.post("/admin/pricing/benchmarks")
async def ingest_external_price_benchmarks(
    body: ExternalMarketPriceBatchIn,
    user: dict = Depends(require_role("admin")),
):
    if any(entry.currency != "GEL" for entry in body.benchmarks):
        raise HTTPException(422, "External benchmark prices must be converted to GEL before ingestion.")
    product_ids = list({entry.product_id for entry in body.benchmarks})
    products = await db.products.find({"id": {"$in": product_ids}}, {"_id": 0, "id": 1}).to_list(len(product_ids))
    existing_ids = {product["id"] for product in products}
    missing = sorted(set(product_ids) - existing_ids)
    if missing:
        raise HTTPException(404, {"message": "Benchmark product not found.", "product_ids": missing})

    accepted = 0
    updated = 0
    for entry in body.benchmarks:
        price = moneylib.q(entry.price)
        observed_at = entry.observed_at.astimezone(timezone.utc)
        fingerprint_value = "|".join((
            entry.product_id, entry.source.casefold(), entry.source_url,
            observed_at.isoformat(), str(price),
        ))
        fingerprint = hashlib.sha256(fingerprint_value.encode("utf-8")).hexdigest()
        result = await db.market_price_benchmarks.update_one(
            {"fingerprint": fingerprint},
            {"$set": {
                "product_id": entry.product_id, "source": entry.source.strip(),
                "source_url": entry.source_url, "price": Decimal128(price), "currency": "GEL",
                "confidence": Decimal128(entry.confidence), "observed_at": observed_at,
                "status": "active", "updated_at": datetime.now(timezone.utc),
            }, "$setOnInsert": {
                "fingerprint": fingerprint, "created_at": datetime.now(timezone.utc),
                "created_by": user["id"],
            }},
            upsert=True,
        )
        if result.upserted_id:
            accepted += 1
        else:
            updated += 1
    return {"accepted": accepted, "updated": updated, "received": len(body.benchmarks)}


def _pricing_decimal(value) -> Decimal:
    if hasattr(value, "to_decimal"):
        value = value.to_decimal()
    return moneylib.q(value)


def _pricing_median(values: List[Decimal]) -> Optional[Decimal]:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return moneylib.q(ordered[middle])
    return moneylib.q((ordered[middle - 1] + ordered[middle]) / Decimal(2))


@api.post("/store/pricing/advisor")
async def store_pricing_advisor(
    body: StorePricingAdvisorIn,
    user: dict = Depends(require_store_permission("canChangePrices")),
):
    owner_id = store_owner_id(user)
    order = await db.orders.find_one({
        "id": body.order_id, "retailer_id": owner_id, "status": "Delivered", "external_order": {"$ne": True},
    }, {"_id": 0, "items": 1, "branch_id": 1})
    if not order:
        raise HTTPException(404, "Delivered purchase not found.")
    item = next((entry for entry in order.get("items", []) if entry.get("product_id") == body.product_id), None)
    if not item:
        raise HTTPException(404, "Purchased product not found.")
    unit_cost = moneylib.q(item.get("unit_price", 0) or 0)
    sales = await db.pos_sales.find(
        {"items.product_id": body.product_id}, {"_id": 0, "retailer_id": 1, "items": 1},
    ).to_list(100000)
    internal_prices_by_retailer = {}
    for sale in sales:
        retailer_id = sale.get("retailer_id")
        if not retailer_id or retailer_id == owner_id:
            continue
        for line in sale.get("items", []):
            if line.get("product_id") == body.product_id:
                try:
                    observed_price = _pricing_decimal(line.get("retail_price"))
                except moneylib.MoneyError:
                    continue
                if observed_price > 0:
                    internal_prices_by_retailer.setdefault(retailer_id, []).append(observed_price)
    internal_retailer_medians = [median for retailer_prices in internal_prices_by_retailer.values()
                                 if (median := _pricing_median(retailer_prices)) is not None]
    internal_median = _pricing_median(internal_retailer_medians) if len(internal_retailer_medians) >= 3 else None

    external_prices_by_source = {}
    benchmarks = getattr(db, "market_price_benchmarks", None)
    if benchmarks is not None:
        observed_after = datetime.now(timezone.utc) - timedelta(days=30)
        external_rows = await benchmarks.find({
            "product_id": body.product_id, "status": "active", "currency": "GEL",
            "observed_at": {"$gte": observed_after},
        }, {"_id": 0, "source": 1, "price": 1, "confidence": 1, "observed_at": 1}).to_list(1000)
        for observation in external_rows:
            source = str(observation.get("source") or "").strip()
            if not source:
                continue
            try:
                confidence = _pricing_decimal(observation.get("confidence", Decimal("1")))
                observed_price = _pricing_decimal(observation.get("price"))
            except moneylib.MoneyError:
                continue
            if confidence >= Decimal("0.80") and observed_price > 0:
                external_prices_by_source.setdefault(source.casefold(), []).append(observed_price)
    provider_medians = [median for source_prices in external_prices_by_source.values()
                        if (median := _pricing_median(source_prices)) is not None]
    external_median = _pricing_median(provider_medians) if len(provider_medians) >= 3 else None

    target_margin = Decimal("0.25")
    margin_floor = moneylib.q(unit_cost / (Decimal(1) - target_margin)) if unit_cost else moneylib.ZERO
    if internal_median is not None and external_median is not None:
        market_reference = moneylib.q(
            internal_median * Decimal("0.70") + external_median * Decimal("0.30"),
        )
        basis = "internal_and_external_benchmark"
    elif internal_median is not None:
        market_reference = internal_median
        basis = "internal_market_benchmark"
    elif external_median is not None:
        market_reference = external_median
        basis = "external_market_benchmark"
    else:
        market_reference = None
        basis = "target_margin_estimate"

    competitive_target = moneylib.q(market_reference * Decimal("0.98")) if market_reference is not None else margin_floor
    recommended = max(margin_floor, competitive_target)
    planned = max(moneylib.ZERO, moneylib.q(body.planned_retail_price)) if body.planned_retail_price is not None else recommended
    profit = moneylib.q(planned - unit_cost)
    margin = moneylib.divide(profit * Decimal(100), planned)
    markup = moneylib.divide(profit * Decimal(100), unit_cost)
    return {
        "product_id": body.product_id,
        "unit_cost": moneylib.as_json(unit_cost),
        "planned_retail_price": moneylib.as_json(planned),
        "net_profit_per_unit": moneylib.as_json(profit),
        "profit_margin_percent": moneylib.as_json(margin),
        "markup_percent": moneylib.as_json(markup),
        "recommended_retail_price": moneylib.as_json(recommended),
        "target_margin_floor": moneylib.as_json(margin_floor),
        "market_reference_price": moneylib.as_json(market_reference) if market_reference is not None else None,
        "market_median_retail_price": moneylib.as_json(internal_median or external_median)
        if internal_median is not None or external_median is not None else None,
        "internal_market_median_retail_price": moneylib.as_json(internal_median) if internal_median is not None else None,
        "internal_market_sample_retailers": len(internal_retailer_medians) if internal_median is not None else 0,
        "external_market_median_retail_price": moneylib.as_json(external_median) if external_median is not None else None,
        "external_market_sample_sources": len(provider_medians) if external_median is not None else 0,
        "market_sample_retailers": len(internal_retailer_medians) if internal_median is not None else 0,
        "recommendation_basis": "market_benchmark" if market_reference is not None else "target_margin_estimate",
        "pricing_method": basis,
        "recommendation_note": "Market anchor is undercut by 2% when the 25% gross-margin floor permits it."
        if market_reference is not None else "No trusted market benchmark; recommendation uses a 25% gross-margin target.",
    }


@api.get("/store/integrations")
async def list_store_integrations(user: dict = Depends(require_store_permission("canManageApi"))):
    return await db.store_integrations.find(
        {"retailer_id": store_owner_id(user)}, {"_id": 0, "token_hash": 0},
    ).sort("created_at", -1).to_list(100)


@api.post("/store/integrations")
async def create_store_integration(
    body: StoreIntegrationIn,
    user: dict = Depends(require_store_permission("canManageApi")),
):
    integration_id = str(uuid.uuid4())
    token = "dlpos_" + secrets.token_urlsafe(32)
    integration = {
        "id": integration_id,
        "retailer_id": store_owner_id(user),
        "software": body.software,
        "location_name": body.location_name,
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "token_prefix": token[:12],
        "active": True,
        "created_at": now_iso(),
        "last_sync_at": None,
    }
    await db.store_integrations.insert_one(dict(integration))
    return {key: value for key, value in integration.items() if key != "token_hash"} | {"token": token}


@api.post("/store/integrations/{integration_id}/rotate")
async def rotate_store_integration(integration_id: str, user: dict = Depends(require_store_permission("canManageApi"))):
    owner_id = store_owner_id(user)
    integration = await db.store_integrations.find_one(
        {"id": integration_id, "retailer_id": owner_id}, {"_id": 0},
    )
    if not integration:
        raise HTTPException(404, "Integration not found.")
    token = "dlpos_" + secrets.token_urlsafe(32)
    await db.store_integrations.update_one({"id": integration_id, "retailer_id": owner_id}, {"$set": {
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "token_prefix": token[:12],
        "active": True,
        "updated_at": now_iso(),
    }})
    return {
        **{key: value for key, value in integration.items() if key != "token_hash"},
        "token_prefix": token[:12],
        "active": True,
        "token": token,
    }


@api.delete("/store/integrations/{integration_id}")
async def disable_store_integration(integration_id: str, user: dict = Depends(require_store_permission("canManageApi"))):
    result = await db.store_integrations.update_one(
        {"id": integration_id, "retailer_id": store_owner_id(user)},
        {"$set": {"active": False, "updated_at": now_iso()}, "$unset": {"token_hash": ""}},
    )
    if result.matched_count == 0:
        raise HTTPException(404, "Integration not found.")
    return {"ok": True}


async def get_pos_integration(authorization: Optional[str]) -> dict:
    scheme, separator, token = (authorization or "").partition(" ")
    if not separator or scheme.lower() != "bearer" or not token.startswith("dlpos_"):
        raise HTTPException(401, "A valid POS integration bearer token is required.")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    integration = await db.store_integrations.find_one(
        {"token_hash": token_hash, "active": True}, {"_id": 0, "token_hash": 0},
    )
    if not integration:
        raise HTTPException(401, "POS integration token is invalid or revoked.")
    return integration


@api.get("/store/integrations/orders")
async def integration_order_feed(
    authorization: Optional[str] = Header(None),
    branch_id: Optional[str] = None,
    updated_since: Optional[str] = None,
    after_id: Optional[str] = None,
):
    integration = await get_pos_integration(authorization)
    query = {
        "retailer_id": integration["retailer_id"],
        "external_order": {"$ne": True},
        "status": "Delivered",
    }
    if branch_id:
        branch = await db.store_branches.find_one(
            {"id": branch_id, "retailer_id": integration["retailer_id"]}, {"_id": 0, "id": 1},
        )
        if not branch:
            raise HTTPException(404, "Branch not found.")
        query["branch_id"] = branch_id
    parsed_updated_since = None
    if updated_since:
        try:
            datetime.fromisoformat(updated_since.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(422, "updated_since must be an ISO-8601 timestamp.")
        if after_id:
            query["$or"] = [
                {"updated_at": {"$gt": updated_since}},
                {"updated_at": updated_since, "id": {"$gt": after_id}},
            ]
        else:
            query["updated_at"] = {"$gte": updated_since}
    orders = await db.orders.find(query, {"_id": 0}).sort([("updated_at", 1), ("id", 1)]).to_list(1001)
    has_more = len(orders) > 1000
    orders = orders[:1000]
    await db.store_integrations.update_one({"id": integration["id"]}, {"$set": {"last_sync_at": now_iso()}})
    return {
        "orders": orders,
        "synced_at": now_iso(),
        "next_updated_since": orders[-1].get("updated_at") if has_more and orders else None,
        "next_id": orders[-1].get("id") if has_more and orders else None,
        "has_more": has_more,
    }


@api.post("/store/integrations/sales")
async def ingest_pos_sales(
    body: List[POSSaleIn],
    authorization: Optional[str] = Header(None),
):
    if len(body) > 200:
        raise HTTPException(422, "A sync batch may contain at most 200 sales.")
    integration = await get_pos_integration(authorization)
    retailer_id = integration["retailer_id"]
    processed, duplicate_ids = [], []
    for sale in body:
        branch = await db.store_branches.find_one(
            {"id": sale.branch_id, "retailer_id": retailer_id, "active": True}, {"_id": 0},
        )
        if not branch:
            raise HTTPException(404, f"Branch not found: {sale.branch_id}")
        existing = await db.pos_sales.find_one(
            {"retailer_id": retailer_id, "source_sale_id": sale.sale_id}, {"_id": 0, "id": 1},
        )
        if existing:
            duplicate_ids.append(sale.sale_id)
            continue
        purchased = await db.orders.find({
            "retailer_id": retailer_id,
            "branch_id": sale.branch_id,
            "status": "Delivered",
            "external_order": {"$ne": True},
        }, {"_id": 0, "items": 1}).to_list(10000)
        costs = {}
        for order in purchased:
            for item in order.get("items", []):
                key = item.get("product_id")
                if key:
                    stat = costs.setdefault(key, [moneylib.ZERO, Decimal(0)])
                    quantity = moneylib.dec(item.get("quantity", 0) or 0)
                    stat[0] += moneylib.dec(item.get("unit_price", 0) or 0) * quantity
                    stat[1] += quantity
        normalized = []
        for item in sale.items:
            product_id = item.product_id
            product = None
            if product_id:
                product = await db.products.find_one({"id": product_id}, {"_id": 0, "id": 1, "name": 1, "sku": 1})
            if not product and item.sku:
                product = await db.products.find_one({"sku": item.sku}, {"_id": 0, "id": 1, "name": 1, "sku": 1})
            product_id = (product or {}).get("id") or product_id
            if not product_id or product_id not in costs or costs[product_id][1] <= 0:
                raise HTTPException(422, "Each POS item must match a product purchased and delivered to this branch.")
            normalized.append({
                "product_id": product_id,
                "sku": item.sku or (product or {}).get("sku", ""),
                "product_name": item.product_name or (product or {}).get("name", ""),
                "quantity": float(item.quantity),
                "retail_price": moneylib.as_json(moneylib.q(item.retail_price)),
                "unit_cost": float((costs[product_id][0] / costs[product_id][1]).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            })
        sold_at = sale.sold_at
        if sold_at.tzinfo is None:
            sold_at = sold_at.replace(tzinfo=timezone.utc)
        sold_at = sold_at.astimezone(timezone.utc)
        document = {
            "id": str(uuid.uuid4()),
            "retailer_id": retailer_id,
            "branch_id": sale.branch_id,
            "integration_id": integration["id"],
            "source_sale_id": sale.sale_id,
            "sold_at": sold_at.isoformat(),
            "items": normalized,
            "created_at": now_iso(),
        }
        await db.pos_sales.insert_one(document)
        processed.append(sale.sale_id)
    await db.store_integrations.update_one({"id": integration["id"]}, {"$set": {"last_sync_at": now_iso()}})
    return {"accepted": processed, "duplicates": duplicate_ids}


@api.get("/store/finance")
async def store_finance(
    supplier_id: Optional[str] = None,
    branch_id: Optional[str] = None,
    payment_status: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user: dict = Depends(require_store_permission("canViewFinancials")),
):
    selected_range = _analytics_date_range(start_date or date_from, end_date or date_to)
    owner_id = store_owner_id(user)
    query = {"retailer_id": owner_id, "external_order": {"$ne": True}, "status": {"$ne": "Cancelled"}}
    if supplier_id:
        query["supplier_id"] = supplier_id
    if branch_id:
        branch = await db.store_branches.find_one(
            {"id": branch_id, "retailer_id": owner_id}, {"_id": 1},
        )
        if not branch:
            raise HTTPException(404, "Branch not found.")
        query["branch_id"] = branch_id
    account_orders = await db.orders.find(query, {"_id": 0}).sort("created_at", -1).to_list(None)
    history_query = {**query, **_analytics_date_query("created_at", selected_range)}
    orders = account_orders if not selected_range else await db.orders.find(
        history_query, {"_id": 0},
    ).sort("created_at", -1).to_list(None)
    credit_balances = await _consignment_outstanding_by_account(supplier_id=supplier_id, retailer_id=owner_id)
    supplier_ids = {order["supplier_id"] for order in account_orders if order.get("supplier_id")}
    connections = getattr(db, "store_distributor_connections", None)
    if connections is not None:
        approved_connections = await connections.find(
            {"store_id": owner_id, "status": "APPROVED"}, {"_id": 0, "distributor_id": 1},
        ).to_list(None)
        supplier_ids.update(
            connection["distributor_id"] for connection in approved_connections
            if connection.get("distributor_id")
        )
    supplier_ids = sorted(supplier_ids)
    terms_docs = await db.credit_terms.find(
        {"retailer_id": owner_id, "supplier_id": {"$in": supplier_ids}}, {"_id": 0},
    ).to_list(None) if supplier_ids else []
    terms_by_supplier = {}
    for terms in terms_docs:
        if terms["supplier_id"] in terms_by_supplier:
            raise HTTPException(409, "Consignment terms are inconsistent; contact the distributor.")
        terms_by_supplier[terms["supplier_id"]] = terms
    finance_orders = []
    for order in orders:
        view = finance_order_view(order, terms_by_supplier.get(order.get("supplier_id")))
        if payment_status and payment_status != "all" and view["payment_status"] != payment_status:
            continue
        finance_orders.append(view)

    accounts = []
    supplier_users = await db.users.find(
        {"id": {"$in": supplier_ids}, "role": "supplier"},
        {"_id": 0, "id": 1, "business_name": 1},
    ).to_list(len(supplier_ids)) if supplier_ids else []
    supplier_names = {supplier["id"]: supplier.get("business_name", "") for supplier in supplier_users}
    for sid in supplier_ids:
        terms = terms_by_supplier.get(sid, {})
        delivered = [
            order for order in account_orders
            if order.get("supplier_id") == sid
            and order.get("status") == "Delivered"
            and order.get("status") != "Cancelled"
        ]
        outstanding = moneylib.total_sum(order_payment_totals(order)[1] for order in delivered)
        credit_used = credit_balances.get((sid, owner_id), moneylib.ZERO)
        raw_limit = terms.get("credit_limit", 0) if terms else 0
        limit = None if raw_limit is None else moneylib.q(raw_limit)
        due_days = terms.get("payment_due_days", 14) if terms else 14
        due_dates = [
            finance_order_view(order, terms).get("payment_due_date")
            for order in delivered if order_payment_totals(order)[1] > 0
        ]
        due_dates = sorted(value for value in due_dates if value)
        accounts.append({
            "supplier_id": sid,
            "supplier_name": supplier_names.get(sid) or next(
                (order.get("supplier_name", "") for order in orders if order.get("supplier_id") == sid), ""
            ),
            "consignment_enabled": terms.get("consignment_enabled", True) if terms else False,
            "credit_limit": moneylib.as_json(limit),
            "outstanding_balance": moneylib.as_json(outstanding),
            "available_credit": moneylib.as_json(
                max(moneylib.ZERO, limit - credit_used) if limit is not None else None
            ),
            "payment_due_days": due_days,
            "next_due_date": due_dates[0] if due_dates else None,
        })
    accounts.sort(key=lambda account: account["supplier_name"].casefold())
    supplier_names = {account["supplier_id"]: account["supplier_name"] for account in accounts}
    due_calendar = []
    for order in account_orders:
        if order.get("status") != "Delivered" or order_payment_totals(order)[1] <= 0:
            continue
        terms = terms_by_supplier.get(order.get("supplier_id"), {})
        view = finance_order_view(order, terms)
        due_date = view.get("payment_due_date")
        if due_date:
            due_calendar.append({
                "date": due_date[:10], "due_at": due_date, "supplier_id": order.get("supplier_id"),
                "supplier_name": supplier_names.get(order.get("supplier_id"), order.get("supplier_name", "")),
                "order_id": order["id"], "order_no": order.get("order_no", ""),
                "amount_due": moneylib.as_json(moneylib.q(view["balance_due"])),
                "payment_status": view["payment_status"],
            })
    due_calendar.sort(key=lambda item: (item["date"], item["supplier_name"].casefold(), item["order_no"]))
    return {"accounts": accounts, "orders": finance_orders, "due_calendar": due_calendar,
            "date_range": {"start_date": selected_range[0].isoformat() if selected_range[0] else None,
                   "end_date": selected_range[1].isoformat() if selected_range[1] else None}
            if selected_range else None}


@api.get("/supplier/credit-accounts")
async def supplier_credit_accounts(
    warehouse_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "finance")
    owner_id = supplier_owner_id(user)
    selected_range = _analytics_date_range(start_date, end_date)
    order_query = {
        "supplier_id": owner_id, "retailer_id": {"$exists": True}, "external_order": {"$ne": True},
        "status": {"$ne": "Cancelled"},
    }
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_warehouse_id:
        order_query["warehouse_id"] = selected_warehouse_id
    all_orders = await db.orders.find(
        order_query,
        {"_id": 0},
    ).sort("created_at", -1).to_list(None)
    history_query = {**order_query, **_analytics_date_query("created_at", selected_range)}
    orders = all_orders if not selected_range else await db.orders.find(
        history_query, {"_id": 0},
    ).sort("created_at", -1).to_list(None)
    credit_balances = await _consignment_outstanding_by_account(supplier_id=owner_id)
    retailer_ids = list({order["retailer_id"] for order in all_orders if order.get("retailer_id")})
    retailers = await db.users.find(
        {"id": {"$in": retailer_ids}, "role": "retailer"},
        {"_id": 0, "id": 1, "business_name": 1},
    ).to_list(len(retailer_ids)) if retailer_ids else []
    retailer_names = {retailer["id"]: retailer.get("business_name", "") for retailer in retailers}
    terms_docs = await db.credit_terms.find(
        {"supplier_id": owner_id, "retailer_id": {"$in": retailer_ids}}, {"_id": 0},
    ).to_list(None) if retailer_ids else []
    terms_by_retailer = {}
    for terms in terms_docs:
        if terms["retailer_id"] in terms_by_retailer:
            raise HTTPException(409, "Consignment terms are inconsistent; contact support.")
        terms_by_retailer[terms["retailer_id"]] = terms
    accounts = []
    for retailer_id in retailer_ids:
        lifetime_orders = [order for order in all_orders if order.get("retailer_id") == retailer_id]
        store_orders = [order for order in orders if order.get("retailer_id") == retailer_id]
        delivered_orders = [order for order in lifetime_orders if order.get("status") == "Delivered"]
        terms = terms_by_retailer.get(retailer_id, {})
        outstanding = moneylib.total_sum(order_payment_totals(order)[1] for order in delivered_orders)
        credit_used = credit_balances.get((owner_id, retailer_id), moneylib.ZERO)
        raw_limit = terms.get("credit_limit", 0) if terms else 0
        limit = None if raw_limit is None else moneylib.q(raw_limit)
        due_calendar = []
        for order in delivered_orders:
            view = finance_order_view(order, terms)
            if view["balance_due"] <= 0 or not view.get("payment_due_date"):
                continue
            due_calendar.append({
                "date": view["payment_due_date"][:10], "due_at": view["payment_due_date"],
                "order_id": order["id"], "order_no": order.get("order_no", ""),
                "amount_due": moneylib.as_json(moneylib.q(view["balance_due"])),
                "payment_status": view["payment_status"],
            })
        due_calendar.sort(key=lambda item: (item["date"], item["order_no"]))
        accounts.append({
            "retailer_id": retailer_id,
            "retailer_name": retailer_names.get(retailer_id) or next(
                (order.get("retailer_name", "") for order in lifetime_orders), ""
            ),
            "consignment_enabled": terms.get("consignment_enabled", True) if terms else False,
            "credit_limit": moneylib.as_json(limit),
            "outstanding_balance": moneylib.as_json(outstanding),
            "available_credit": moneylib.as_json(
                max(moneylib.ZERO, limit - credit_used) if limit is not None else None
            ),
            "payment_due_days": terms.get("payment_due_days", 14) if terms else 14,
            "period_sales": moneylib.as_json(moneylib.total_sum(
                order.get("total") for order in store_orders if order.get("status") != "Cancelled"
            )),
            "period_order_count": len(store_orders),
            "due_calendar": due_calendar,
            "orders": [finance_order_view(order, terms) for order in store_orders],
        })
    accounts.sort(key=lambda account: account["retailer_name"].casefold())
    return accounts


async def _supplier_store_management_snapshot(distributor_id: str, retailer_id: str) -> dict:
    connection = await db.store_distributor_connections.find_one({
        "store_id": retailer_id, "distributor_id": distributor_id, "status": "APPROVED",
    }, {"_id": 0})
    if not connection:
        raise HTTPException(404, "Approved store connection not found.")
    store = await db.users.find_one(
        {"id": retailer_id, "role": "retailer"},
        {"_id": 0, "id": 1, "name": 1, "business_name": 1, "email": 1, "phone": 1, "city": 1, "address": 1},
    )
    if not store:
        raise HTTPException(404, "Store not found.")
    orders = await db.orders.find({
        "supplier_id": distributor_id, "retailer_id": retailer_id, "external_order": {"$ne": True},
    }, {"_id": 0}).sort("created_at", -1).to_list(None)
    terms_documents = await db.credit_terms.find(
        {"supplier_id": distributor_id, "retailer_id": retailer_id}, {"_id": 0},
    ).to_list(2)
    if len(terms_documents) > 1:
        raise HTTPException(409, "Consignment terms are inconsistent; contact support.")
    terms = terms_documents[0] if terms_documents else {}
    now = datetime.now(timezone.utc)
    delivered_orders = [order for order in orders if order.get("status") == "Delivered"]
    outstanding = moneylib.total_sum(order_payment_totals(order)[1] for order in delivered_orders)
    credit_used = await _consignment_outstanding_for_store(distributor_id, retailer_id)
    raw_limit = terms.get("credit_limit", 0) if terms else 0
    credit_limit = None if raw_limit is None else moneylib.q(raw_limit)
    due_orders = []
    overdue_balance = moneylib.ZERO
    for order in delivered_orders:
        view = finance_order_view(order, terms, now=now)
        balance = moneylib.q(view.get("balance_due", 0) or 0)
        if balance <= 0:
            continue
        overdue = view.get("payment_status") == "overdue"
        if overdue:
            overdue_balance += balance
        due_orders.append({
            "id": order["id"], "order_no": order.get("order_no", ""),
            "balance_due": moneylib.as_json(balance), "payment_due_date": view.get("payment_due_date"),
            "payment_status": view.get("payment_status"), "overdue": overdue,
        })

    turnover = moneylib.total_sum(
        order.get("total", 0) for order in orders if order.get("status") not in {"Cancelled", "Rejected"}
    )
    return {
        "store": store,
        "connection": {
            "id": connection["id"], "status": connection.get("status"),
            "created_at": connection.get("created_at"), "updated_at": connection.get("updated_at"),
            "discount_percent": float(connection.get("discount_percent") or 0),
            "order_blocked": bool(connection.get("order_blocked")),
            "order_blocked_reason": connection.get("order_blocked_reason", ""),
            "order_blocked_reason_code": connection.get("order_blocked_reason_code", ""),
            "order_blocked_debt_amount": connection.get("order_blocked_debt_amount", 0),
            "order_blocked_at": connection.get("order_blocked_at"),
            "order_unblocked_at": connection.get("order_unblocked_at"),
            "last_order_block_reason": connection.get("last_order_block_reason", ""),
            "order_block_history": connection.get("order_block_history", []),
            "last_status_sms_status": connection.get("last_status_sms_status", ""),
            "last_status_sms_at": connection.get("last_status_sms_at"),
        },
        "statistics": {
            "order_count": len(orders),
            "active_order_count": sum(order.get("status") in {"Processing", "In Transit"} for order in orders),
            "delivered_order_count": len(delivered_orders),
            "turnover": moneylib.as_json(turnover),
            "first_order_at": min((order.get("created_at", "") for order in orders), default=None),
            "last_order_at": orders[0].get("created_at") if orders else None,
        },
        "credit": {
            "consignment_enabled": terms.get("consignment_enabled", True) if terms else False,
            "credit_limit": moneylib.as_json(
                credit_limit
            ),
            "available_credit": moneylib.as_json(
                max(moneylib.ZERO, credit_limit - credit_used) if credit_limit is not None else None
            ),
            "payment_due_days": terms.get("payment_due_days", 14) if terms else None,
            "outstanding_balance": moneylib.as_json(outstanding),
            "overdue_balance": moneylib.as_json(overdue_balance),
            "overdue_order_count": sum(item["overdue"] for item in due_orders),
            "due_orders": due_orders,
        },
        "recent_orders": [finance_order_view(order, terms, now=now) for order in orders[:10]],
    }


async def _notify_store_order_access_change(
    distributor_id: str, store: dict, connection_id: str, message: str, event: str,
) -> dict:
    try:
        await notify(store["id"], message, "distributor_order_access", distributor_id=distributor_id)
    except Exception:
        logger.exception("Could not create in-app store order-access notification.")
    try:
        sms_result = await sms_service.send_sms(store.get("phone", ""), message)
    except Exception:
        logger.exception("Store status SMS adapter raised unexpectedly.")
        sms_result = {"status": "failed", "error": "adapter_error"}
    try:
        await db.store_distributor_connections.update_one(
            {"id": connection_id, "distributor_id": distributor_id},
            {"$set": {"last_status_sms_status": sms_result["status"],
                      "last_status_sms_at": now_iso(), "last_status_sms_event": event}},
        )
    except Exception:
        logger.exception("Could not save store status SMS delivery result.")
    return sms_result


@api.get("/supplier/stores/{retailer_id}/management")
async def get_supplier_store_management(retailer_id: str, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    return await _supplier_store_management_snapshot(distributor_id, retailer_id)


@api.post("/supplier/stores/{retailer_id}/freeze")
async def freeze_supplier_store(
    retailer_id: str, body: StoreOrderBlockIn, user: dict = Depends(require_role("supplier")),
):
    distributor_id = _require_distributor_owner(user)
    snapshot = await _supplier_store_management_snapshot(distributor_id, retailer_id)
    connection = snapshot["connection"]
    if connection["order_blocked"]:
        raise HTTPException(409, "Store ordering is already frozen for this distributor.")
    now = now_iso()
    history_entry = {
        "action": "frozen", "reason_code": body.reason_code, "reason": body.reason.strip(),
        "at": now, "by": user.get("id", ""),
    }
    result = await db.store_distributor_connections.update_one(
        {"id": connection["id"], "distributor_id": distributor_id, "status": "APPROVED",
         "order_blocked": {"$ne": True}},
        {"$set": {"order_blocked": True, "order_blocked_reason_code": body.reason_code,
                   "order_blocked_reason": body.reason.strip(), "order_blocked_debt_amount": snapshot["credit"]["outstanding_balance"],
                   "order_blocked_at": now, "order_blocked_by": user.get("id", ""), "updated_at": now},
         "$push": {"order_block_history": {"$each": [history_entry], "$slice": -20}}},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Store connection changed; reload and try again.")
    message = (f"{user.get('business_name', 'დისტრიბუტორმა')} დროებით შეაჩერა შეკვეთების მიღება. "
               f"მიზეზი: {body.reason.strip()}")
    sms_result = await _notify_store_order_access_change(
        distributor_id, snapshot["store"], connection["id"], message, "frozen",
    )
    return {"ok": True, "order_blocked": True, "sms": sms_result}


@api.post("/supplier/stores/{retailer_id}/activate")
async def activate_supplier_store(retailer_id: str, user: dict = Depends(require_role("supplier"))):
    distributor_id = _require_distributor_owner(user)
    snapshot = await _supplier_store_management_snapshot(distributor_id, retailer_id)
    connection = snapshot["connection"]
    if not connection["order_blocked"]:
        raise HTTPException(409, "Store ordering is already active for this distributor.")
    if moneylib.q(snapshot["credit"]["overdue_balance"]) > 0:
        raise HTTPException(409, {
            "code": "OVERDUE_BALANCE_REMAINS",
            "message": "Settle the overdue balance before reactivating store orders.",
            "overdue_balance": snapshot["credit"]["overdue_balance"],
        })
    now = now_iso()
    history_entry = {"action": "activated", "at": now, "by": user.get("id", "")}
    result = await db.store_distributor_connections.update_one(
        {"id": connection["id"], "distributor_id": distributor_id, "status": "APPROVED", "order_blocked": True},
        {"$set": {"order_blocked": False, "last_order_block_reason": connection["order_blocked_reason"],
                   "order_unblocked_at": now, "updated_at": now},
         "$unset": {"order_blocked_debt_amount": ""},
         "$push": {"order_block_history": {"$each": [history_entry], "$slice": -20}}},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Store connection changed; reload and try again.")
    message = f"{user.get('business_name', 'დისტრიბუტორმა')} განაახლა შეკვეთების მიღება. მაღაზია კვლავ აქტიურია."
    sms_result = await _notify_store_order_access_change(
        distributor_id, snapshot["store"], connection["id"], message, "activated",
    )
    return {"ok": True, "order_blocked": False, "sms": sms_result}


@api.put("/supplier/stores/{retailer_id}/credit")
async def update_store_credit_terms(
    retailer_id: str,
    body: StoreCreditTermsIn,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "finance")
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can change store credit terms.")
    owner_id = supplier_owner_id(user)
    connections = getattr(db, "store_distributor_connections", None)
    connection = await connections.find_one(
        {"store_id": retailer_id, "distributor_id": owner_id, "status": "APPROVED"},
        {"_id": 0, "store_id": 1},
    ) if connections is not None else None
    relationship = await db.orders.find_one({
        "supplier_id": owner_id, "retailer_id": retailer_id, "external_order": {"$ne": True},
    }, {"_id": 0, "retailer_name": 1})
    if not relationship and not connection:
        raise HTTPException(404, "Store not found for this distributor.")
    retailer = await db.users.find_one(
        {"id": retailer_id, "role": "retailer"}, {"_id": 0, "business_name": 1},
    )
    if not retailer:
        raise HTTPException(404, "Store not found.")
    async def commit(session):
        now = now_iso()
        previous_documents = await db.credit_terms.find(
            {"supplier_id": owner_id, "retailer_id": retailer_id}, {"_id": 0}, session=session,
        ).to_list(2)
        if len(previous_documents) > 1:
            raise HTTPException(409, "Consignment terms are inconsistent; contact support.")
        previous_terms = previous_documents[0] if previous_documents else None
        consignment_enabled = (
            body.consignment_enabled if body.consignment_enabled is not None
            else previous_terms.get("consignment_enabled", True) if previous_terms else False
        )
        raw_credit_limit = body.credit_limit
        terms = {
            "supplier_id": owner_id,
            "retailer_id": retailer_id,
            "supplier_name": user.get("business_name", ""),
            "retailer_name": retailer.get("business_name") or (relationship or {}).get("retailer_name", ""),
            "consignment_enabled": consignment_enabled,
            "credit_limit": None if raw_credit_limit is None else moneylib.as_json(moneylib.q(raw_credit_limit)),
            "payment_due_days": body.payment_due_days,
            "updated_at": now,
        }
        fields = ("consignment_enabled", "credit_limit", "payment_due_days")
        if previous_terms and all(
            previous_terms.get(field, True if field == "consignment_enabled" else None) == terms[field]
            for field in fields
        ):
            return {**terms, "updated_at": previous_terms.get("updated_at", now)}
        if previous_terms:
            result = await db.credit_terms.update_one(
                {"supplier_id": owner_id, "retailer_id": retailer_id},
                {"$set": terms, "$inc": {"consignment_checkout_version": 1}}, session=session,
            )
        else:
            terms_id = "credit-terms:" + hashlib.sha256(
                f"{owner_id}:{retailer_id}".encode("utf-8"),
            ).hexdigest()
            result = await db.credit_terms.update_one(
                {"_id": terms_id},
                {"$set": terms, "$setOnInsert": {"created_at": now},
                 "$inc": {"consignment_checkout_version": 1}}, upsert=True, session=session,
            )
        if result.matched_count == 0 and result.upserted_id is None:
            raise HTTPException(409, "Consignment terms changed; reload and try again.")
        await log_financial_event(
            "credit_terms_changed", user, "credit_terms", f"{owner_id}:{retailer_id}",
            before={k: previous_terms.get(k) for k in fields} if previous_terms else None,
            after={k: terms[k] for k in fields}, session=session, audit_collection=audit_collection,
        )
        return terms

    try:
        audit_collection = await _commission_transactional_audit("Credit terms")
        async with await client.start_session() as session:
            return await session.with_transaction(commit)
    except DuplicateKeyError as error:
        raise HTTPException(409, "Consignment terms changed; reload and try again.") from error
    except PyMongoError as error:
        logger.exception("Credit terms transaction failed")
        raise HTTPException(503, "Credit terms could not be saved; retry after checking the current terms.") from error


@api.post("/supplier/orders/{oid}/payments")
async def record_order_payment(
    oid: str,
    body: OrderPaymentIn,
    warehouse_id: Optional[str] = None,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    user: dict = Depends(require_role("supplier")),
):
    if not idempotency_key or not re.fullmatch(r"[A-Za-z0-9_\-:.]{8,128}", idempotency_key):
        raise HTTPException(400, "A valid Idempotency-Key is required to record a payment.")
    require_supplier_permission(user, "finance")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    payload = body.model_dump(mode="json")
    fingerprint = hashlib.sha256(json.dumps(
        {"payment": payload, "warehouse_id": selected_warehouse_id},
        sort_keys=True, ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    request_id = hashlib.sha256(json.dumps(
        [owner_id, user["id"], oid, idempotency_key], ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    legacy_id = f"order-payment:{oid}:{user['id']}:{idempotency_key}"
    legacy_fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode()
    ).hexdigest()

    def replay(record):
        if record["fingerprint"] != fingerprint:
            raise HTTPException(422, "Idempotency-Key was already used with a different request.")
        return record["response"]

    async def commit(session):
        record = await db.order_payment_requests.find_one({"_id": request_id}, session=session)
        if record:
            return replay(record)
        legacy = await db.idempotency_keys.find_one({"_id": legacy_id}, session=session)
        if legacy:
            if legacy.get("fingerprint") != legacy_fingerprint:
                raise HTTPException(422, "Idempotency-Key was already used with a different request.")
            if legacy.get("state") != "done":
                raise HTTPException(409, "A request with this Idempotency-Key is still being processed.")
            response = legacy["response"]
        else:
            response = await _record_order_payment(
                oid, body, owner_id, selected_warehouse_id, user, session, audit_collection,
            )
        await db.order_payment_requests.insert_one(
            {"_id": request_id, "fingerprint": fingerprint, "response": response, "created_at": now_iso()},
            session=session,
        )
        return response

    try:
        audit_collection = await _commission_transactional_audit("Order payments")
        async with await client.start_session() as session:
            return await session.with_transaction(commit)
    except DuplicateKeyError:
        record = await db.order_payment_requests.find_one({"_id": request_id})
        if record:
            return replay(record)
        logger.exception("Order payment encountered an unexpected duplicate key")
        raise HTTPException(503, "Payment status could not be confirmed; retry with the same key.")
    except PyMongoError as error:
        logger.exception("Order payment transaction failed")
        raise HTTPException(503, "Payment status could not be confirmed; retry with the same key.") from error


async def _record_order_payment(
    oid: str, body: OrderPaymentIn, owner_id: str, selected_warehouse_id: Optional[str],
    user: dict, session, audit_collection,
):
    order_query = {"id": oid, "supplier_id": owner_id}
    if selected_warehouse_id:
        order_query["warehouse_id"] = selected_warehouse_id
    order = await db.orders.find_one(order_query, {"_id": 0}, session=session)
    if not order or order.get("external_order"):
        raise HTTPException(404, "Order not found.")
    if order.get("status") == "Cancelled":
        raise HTTPException(409, "Payments cannot be recorded for a cancelled order.")
    total, balance_float = order_payment_totals(order)
    balance = moneylib.q(balance_float)
    amount = moneylib.q(body.amount)
    if amount <= 0:
        raise HTTPException(422, "Payment amount must be at least ₾0.01.")
    if amount > balance:
        raise HTTPException(409, "Payment amount exceeds the remaining order balance.")
    paid_before = moneylib.q(total) - balance
    amount_value = moneylib.as_json(amount)
    entry = {
        "id": str(uuid.uuid4()),
        "amount": amount_value,
        "method": body.method,
        "reference": body.reference.strip(),
        "note": body.note.strip(),
        "recorded_by": user.get("business_name") or user.get("name", ""),
        "recorded_at": now_iso(),
        "automatic": False,
        "bank_account_snapshot": order.get("bank_account_snapshot"),
    }
    result = await db.orders.update_one(
        {
            "id": oid,
            "supplier_id": owner_id,
            "status": {"$ne": "Cancelled"},
            "$expr": {
                "$lte": [
                    {"$add": [{"$ifNull": ["$amount_paid", 0]}, amount_value]},
                    "$total",
                ],
            },
        },
        {
            "$inc": {"amount_paid": amount_value},
            "$push": {"payment_entries": entry},
            "$set": {"updated_at": now_iso()},
        }, session=session,
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Order balance changed. Refresh and try again.")
    updated = await db.orders.find_one({"id": oid, "supplier_id": owner_id}, {"_id": 0}, session=session)
    payment_fields = order_payment_fields(updated)
    await db.orders.update_one({"id": oid, "supplier_id": owner_id}, {"$set": payment_fields}, session=session)
    updated.update(payment_fields)
    await log_financial_event(
        "payment_recorded", user, "order", oid,
        before={"amount_paid": moneylib.as_json(paid_before), "balance": moneylib.as_json(balance)},
        after={"amount_paid": moneylib.as_json(paid_before + amount), "balance": moneylib.as_json(balance - amount)},
        payment_entry_id=entry["id"], amount=amount_value, session=session, audit_collection=audit_collection,
    )
    terms = await db.credit_terms.find_one(
        {"supplier_id": owner_id, "retailer_id": order.get("retailer_id")}, {"_id": 0}, session=session,
    )
    return finance_order_view(updated, terms)


@api.post("/orders/{oid}/reorder")
async def reorder_preview(oid: str, user: dict = Depends(require_role("retailer"))):
    """Current price/stock for the products of a past order, ready to drop into the cart."""
    order = await db.orders.find_one({"id": oid, "retailer_id": store_owner_id(user)}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    ids = [i.get("product_id") for i in order.get("items", []) if i.get("product_id")]
    products = {p["id"]: p for p in await db.products.find({"id": {"$in": ids}}, {"_id": 0}).to_list(len(ids) or 1)} if ids else {}
    retailer_id = store_owner_id(user)
    priced_products = await _apply_partner_pricing(list(products.values()), retailer_id) if products else []
    products = {product["id"]: product for product in priced_products}
    routing_address = await _store_routing_address(user, order.get("branch_id"), order.get("delivery_address") or "")
    warehouse_by_supplier = {}
    for product in products.values():
        supplier_id = product.get("supplier_id")
        if supplier_id not in warehouse_by_supplier:
            warehouse_by_supplier[supplier_id] = await _warehouse_for_supplier_location(supplier_id, routing_address)
        product["stock"] = await available_product_stock(
            supplier_id, product["id"], warehouse_by_supplier[supplier_id], product.get("stock"),
        )
    available, skipped = [], []
    for item in order.get("items", []):
        p = products.get(item.get("product_id"))
        wanted = int(item.get("quantity") or 1)
        if p and not p.get("can_order"):
            skipped.append({"name": p.get("name") or item.get("name"), "reason": "connection_required"})
            continue
        if not p or int(p.get("stock") or 0) <= 0:
            skipped.append({"name": item.get("name"), "reason": "unavailable"})
            continue
        stock = int(p.get("stock") or 0)
        qty = max(int(p.get("moq") or 1), min(wanted, stock))
        if qty > stock:
            skipped.append({"name": item.get("name"), "reason": "unavailable"})
            continue
        available.append({
            "id": p["id"], "name": p.get("name"), "image": p.get("image", ""),
            "supplier_id": p.get("supplier_id"), "supplier_name": p.get("supplier_name", ""),
            "moq": p.get("moq", 1), "tier_pricing": p.get("tier_pricing", []),
            "price_per_unit": store_order_unit_price(p, qty), "stock": stock,
            "quantity": qty, "limited": qty < wanted,
        })
    return {"items": available, "skipped": skipped}


@api.get("/orders/{oid}/invoice.pdf")
async def order_invoice_pdf(
    oid: str, warehouse_id: Optional[str] = None, user: dict = Depends(get_current_user),
):
    order = await db.orders.find_one({"id": oid, "external_order": {"$ne": True}}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    if user["role"] == "retailer":
        if order.get("retailer_id") != store_owner_id(user):
            raise HTTPException(404, "Order not found.")
        if not effective_store_permissions(user)["canViewFinancials"]:
            raise HTTPException(403, "Permission required: canViewFinancials")
        if user.get("store_access_role", "global_admin") != "global_admin":
            assigned_branch_id = user.get("assigned_branch_id")
            if not assigned_branch_id or order.get("branch_id") != assigned_branch_id:
                raise HTTPException(404, "Order not found.")
    if user["role"] == "supplier":
        require_supplier_permission(user, "finance")
        selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
        if order.get("supplier_id") != supplier_owner_id(user) or (
            selected_warehouse_id and order.get("warehouse_id") != selected_warehouse_id
        ):
            raise HTTPException(404, "Order not found.")
    if user["role"] not in {"retailer", "supplier"}:
        raise HTTPException(403, "Not allowed.")
    if order.get("status") == "Cancelled":
        raise HTTPException(409, "ინვოისი გაუქმებული შეკვეთისთვის ხელმისაწვდომი არ არის.")
    pdf = await _render_order_invoice(order)
    return StreamingResponse(
        io.BytesIO(pdf),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{order["order_no"]}-invoice.pdf"'},
    )


async def _render_order_invoice(order: dict) -> bytes:
    order.setdefault("amount_paid", order.get("total", 0) if order.get("paid_at_checkout") or order.get("payment_status") == "Succeeded" else 0)
    supplier = await db.users.find_one(
        {"id": order.get("supplier_id")}, {"_id": 0, "password_hash": 0},
    ) or {}
    supplier = _decrypt_sensitive_fields(supplier)
    buyer = await db.users.find_one(
        {"id": order.get("retailer_id")}, {"_id": 0, "password_hash": 0},
    ) or {}
    terms = await db.credit_terms.find_one(
        {"supplier_id": order.get("supplier_id"), "retailer_id": order.get("retailer_id")},
        {"_id": 0},
    )
    due_date = finance_order_view(order, terms).get("payment_due_date")
    connections = getattr(db, "store_distributor_connections", None)
    connection = (await connections.find_one(
        {"store_id": order.get("retailer_id"), "distributor_id": order.get("supplier_id")},
        {"_id": 0, "discount_percent": 1},
    ) if connections is not None else None) or {}
    product_ids = [i.get("product_id") for i in order.get("items", []) if i.get("product_id")]
    products_collection = getattr(db, "products", None)
    products = {
        p["id"]: p for p in (await products_collection.find(
            {"id": {"$in": product_ids}}, {"_id": 0, "id": 1, "sku": 1, "discount_exempt": 1},
        ).to_list(len(product_ids) or 1) if products_collection is not None and product_ids else [])
    }
    order["items"] = [
        {**i, "sku": i.get("sku") or products.get(i.get("product_id"), {}).get("sku", ""),
         "discount_exempt": bool(i.get("discount_exempt") or products.get(i.get("product_id"), {}).get("discount_exempt"))}
        for i in order.get("items", [])
    ]
    order["discount_percent"] = float(connection.get("discount_percent") or 0)
    return build_order_invoice_pdf(order, supplier=supplier, buyer=buyer, due_date=due_date)


@api.post("/orders/{oid}/invoice/share")
async def share_order_invoice(
    oid: str, body: OrderInvoiceShareIn, user: dict = Depends(get_current_user),
):
    order = await db.orders.find_one({"id": oid, "external_order": {"$ne": True}}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    if user["role"] == "retailer":
        if order.get("retailer_id") != store_owner_id(user):
            raise HTTPException(404, "Order not found.")
        if not effective_store_permissions(user)["canViewFinancials"]:
            raise HTTPException(403, "Permission required: canViewFinancials")
        if user.get("store_access_role", "global_admin") != "global_admin":
            assigned_branch_id = user.get("assigned_branch_id")
            if not assigned_branch_id or order.get("branch_id") != assigned_branch_id:
                raise HTTPException(404, "Order not found.")
    elif user["role"] == "supplier":
        require_supplier_permission(user, "finance")
        if order.get("supplier_id") != supplier_owner_id(user):
            raise HTTPException(404, "Order not found.")
    else:
        raise HTTPException(403, "Not allowed.")
    new_email = str(body.email).strip().lower() if body.email else ""
    recipient = new_email or str(user.get("accountant_email") or "").strip()
    if not recipient:
        raise HTTPException(422, "Accountant email is not set.")
    sender_name = user.get("business_name") or user.get("name") or "Distro Logistics user"
    ref = order.get("payment_reference", "")
    if order.get("status") == "Cancelled":
        raise HTTPException(409, "ინვოისი გაუქმებული შეკვეთისთვის ხელმისაწვდომი არ არის.")
    order_no = order.get("order_no", "")
    pdf = await _render_order_invoice(order)
    html = (
        f"<h2>Invoice {html_escape(order_no)} / ინვოისი {html_escape(order_no)}</h2>"
        f"<p>Sent by: {html_escape(sender_name)}</p>"
        f"<p>Total: ₾{float(order.get('total', 0) or 0):.2f}</p>"
        f"<p>Payment method: {html_escape(str(order.get('payment_method') or 'cash'))}</p>"
        + (f"<p><strong>Payment reference:</strong> {html_escape(ref)}</p>" if ref else "")
        + f"<p>The full invoice PDF is attached to this email (Invoice_{html_escape(order_no)}.pdf). / "
          "ინვოისის სრული PDF დოკუმენტი მიმაგრებულია ამ წერილზე.</p>"
    )
    sent, reason = await try_send_email_detailed(
        to=recipient,
        subject=f"Invoice {order_no} from {sender_name}",
        html=html,
        attachments=[{"filename": f"Invoice_{order_no}.pdf", "content": pdf, "content_type": "application/pdf"}],
    )
    if not sent:
        raise HTTPException(503, f"ინვოისის გაგზავნა ვერ მოხერხდა. მიზეზი: {reason}")
    if new_email and new_email != (user.get("accountant_email") or "").lower():
        await db.users.update_one({"id": user["id"]}, {"$set": {"accountant_email": new_email}})
    return {"ok": True, "email": recipient}


@api.get("/supplier/stores")
async def list_supplier_stores(
    warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "orders")
    owner_id = supplier_owner_id(user)
    order_query = {"supplier_id": owner_id}
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_warehouse_id:
        order_query["warehouse_id"] = selected_warehouse_id
    orders = await db.orders.find(
        order_query,
        {"_id": 0, "retailer_id": 1, "retailer_name": 1, "delivery_address": 1,
         "customer_phone": 1, "route_coordinates": 1, "created_at": 1},
    ).sort("created_at", -1).to_list(2000)
    retailer_ids = list({
        order["retailer_id"] for order in orders
        if order.get("retailer_id")
    })
    retailers = await db.users.find(
        {"id": {"$in": retailer_ids}, "role": "retailer"},
        {"_id": 0, "id": 1, "phone": 1, "address": 1},
    ).to_list(len(retailer_ids)) if retailer_ids else []
    retailer_profiles = {retailer["id"]: retailer for retailer in retailers}

    stores = {}
    for order in orders:
        retailer_id = order.get("retailer_id") or ""
        retailer = retailer_profiles.get(retailer_id, {})
        name = (order.get("retailer_name") or "").strip()
        address = (order.get("delivery_address") or retailer.get("address") or "").strip()
        if not name or not address:
            continue
        key = retailer_id or f"{name.casefold()}|{address.casefold()}"
        store = stores.setdefault(key, {
            "id": key,
            "name": name,
            "address": address,
            "phone": (order.get("customer_phone") or retailer.get("phone") or "").strip(),
            "route_coordinates": order.get("route_coordinates"),
        })
        if not store["phone"]:
            store["phone"] = (order.get("customer_phone") or retailer.get("phone") or "").strip()
        if not store.get("route_coordinates") and order.get("route_coordinates"):
            store["route_coordinates"] = order["route_coordinates"]
    return sorted(stores.values(), key=lambda store: store["name"].casefold())


@api.post("/external-orders")
async def create_external_order(
    body: ManualExternalOrderIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "orders")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    routed_warehouse_id = selected_warehouse_id or await _warehouse_for_supplier_location(
        owner_id, body.delivery_address,
    )
    route_coordinates = _saved_route_coordinates(body.model_dump())
    if not route_coordinates:
        raise HTTPException(409, "Pin the external delivery address on the map before saving the order.")
    order_id = str(uuid.uuid4())
    order_no = "EXT-" + order_id[:8].upper()
    item_product_id = str(uuid.uuid4())
    reserved_items = []
    if body.product_id:
        product = await db.products.find_one({"id": body.product_id, "supplier_id": owner_id}, {"_id": 0, "id": 1})
        if not product:
            raise HTTPException(404, "Product not found.")
        item_product_id = product["id"]
        reserved_items = await deduct_inventory(
            [{"supplier_id": owner_id, "product_id": item_product_id,
              "warehouse_id": routed_warehouse_id, "quantity": body.quantity}],
            sale_source="external", reference=order_no,
            out_of_stock_detail="Insufficient stock for this product.",
        )
    item = {
        "product_id": item_product_id,
        "name": body.item_name,
        "image": "",
        "supplier_id": owner_id,
        "quantity": body.quantity,
        "unit_price": moneylib.as_json(moneylib.q(body.unit_price)),
    }
    order = {
        "id": order_id,
        "order_no": order_no,
        "retailer_id": "",
        "retailer_name": body.customer_name,
        "retailer_tax_id": "",
        "retailer_establishment": "",
        "supplier_id": owner_id,
        "warehouse_id": routed_warehouse_id,
        "supplier_name": user.get("business_name") or user.get("name", ""),
        "supplier_tax_id": user.get("identification_number", ""),
        "items": [item],
        "total": moneylib.as_json(moneylib.q(moneylib.dec(body.unit_price) * body.quantity)),
        "service_fee": 0,
        "fee_payer": "",
        "fee_type": "",
        "fee_value": 0,
        "status": "Processing",
        "delivery_address": body.delivery_address,
        "route_coordinates": route_coordinates, "route_address": body.delivery_address,
        "customer_phone": body.customer_phone.strip(),
        "notes": body.notes or "",
        "delivery_window": body.delivery_window or "",
        "payment_method": "external",
        "amount_paid": 0,
        "payment_entries": [],
        "payment_status": "External",
        "external_order": True,
        "source": "external",
        "sale_source": "external",
        "is_external": True,
        "external_order_source": "supplier_manual_entry",
        "timeline": [{"status": "Processing", "at": now_iso()}],
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    try:
        await _insert_orders_with_suspension_guard([order])
    except Exception:
        await restore_inventory(reserved_items)
        raise
    return clean(order)


class ExternalSaleLine(BaseModel):
    product_id: Optional[str] = Field(default=None, max_length=100)
    sku: Optional[str] = Field(default=None, max_length=100)
    barcode: Optional[str] = Field(default=None, max_length=100)
    external_id: Optional[str] = Field(default=None, max_length=100)
    quantity: int = Field(ge=1, le=1000000)
    unit_price: Optional[float] = Field(default=None, ge=0)


class ExternalSaleSyncIn(BaseModel):
    external_ref: Optional[str] = Field(default=None, max_length=120)
    source_system: str = Field(default="", max_length=60)
    customer_name: str = Field(default="External sale", max_length=160)
    items: List[ExternalSaleLine] = Field(min_length=1, max_length=500)


class InventorySyncLine(BaseModel):
    product_id: Optional[str] = Field(default=None, max_length=100)
    sku: Optional[str] = Field(default=None, max_length=100)
    barcode: Optional[str] = Field(default=None, max_length=100)
    external_id: Optional[str] = Field(default=None, max_length=100)
    quantity: int = Field(ge=0, le=100000000)


class InventorySyncIn(BaseModel):
    source_system: str = Field(default="", max_length=60)
    mode: str = Field(default="set", pattern="^(set|add)$")
    items: List[InventorySyncLine] = Field(min_length=1, max_length=5000)


async def _find_supplier_product(owner_id: str, line) -> Optional[dict]:
    for field in ("product_id", "sku", "barcode", "external_id"):
        value = (getattr(line, field, None) or "").strip()
        if not value:
            continue
        keys = ("id", "sku", "barcode", "external_id") if field == "product_id" else (field,)
        for key in keys:
            product = await db.products.find_one({"supplier_id": owner_id, key: value}, {"_id": 0})
            if product:
                return product
        return None
    return None


class ErpSaleLine(BaseModel):
    productId: str = Field(min_length=1, max_length=100)
    quantity: int = Field(ge=1, le=1000000)
    price: Optional[float] = Field(default=None, ge=0)


class ErpSaleIn(BaseModel):
    storeName: str = Field(min_length=1, max_length=160)
    items: List[ErpSaleLine] = Field(min_length=1, max_length=500)
    externalRef: Optional[str] = Field(default=None, max_length=120)
    sourceSystem: str = Field(default="", max_length=60)


async def _default_warehouse_id(owner_id: str) -> Optional[str]:
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    if warehouse_collection is None:
        return None
    default = await warehouse_collection.find_one(
        {"supplier_id": owner_id, "active": True, "is_default": True}, {"_id": 0, "id": 1},
    )
    return default["id"] if default else None


async def record_external_sale(
    supplier: dict, owner_id: str, customer_name: str, lines: list, external_ref: Optional[str],
    source_system: str, warehouse_id: Optional[str],
) -> dict:
    """Create a source='external' (0% commission) order and deduct central stock immediately."""
    if external_ref:
        existing = await db.orders.find_one({"supplier_id": owner_id, "external_ref": external_ref}, {"_id": 0})
        if existing:
            return {**clean(existing), "duplicate": True}
    selected_warehouse_id = warehouse_id or await _default_warehouse_id(owner_id)

    merged, missing = {}, []
    for index, line in enumerate(lines):
        product = await _find_supplier_product(owner_id, line)
        if not product:
            missing.append(index)
            continue
        price = moneylib.as_json(moneylib.q(line.unit_price if line.unit_price is not None
                                            else product.get("price_per_unit", 0)))
        if product["id"] in merged:
            merged[product["id"]]["quantity"] += line.quantity
        else:
            merged[product["id"]] = {
                "product_id": product["id"], "name": product["name"], "image": product.get("image", ""),
                "supplier_id": owner_id, "quantity": line.quantity, "unit_price": price,
            }
    if missing:
        raise HTTPException(404, f"Products not found for item positions: {missing}")
    items = list(merged.values())

    order_id = str(uuid.uuid4())
    order_no = "EXT-" + order_id[:8].upper()
    await deduct_inventory(
        [{"supplier_id": owner_id, "product_id": i["product_id"],
          "warehouse_id": selected_warehouse_id, "quantity": i["quantity"]} for i in items],
        sale_source="external", reference=order_no,
        out_of_stock_detail="Insufficient stock for one or more products.",
    )
    total = moneylib.as_json(moneylib.total_sum(moneylib.dec(i["unit_price"]) * i["quantity"] for i in items))
    now = now_iso()
    order = {
        "id": order_id, "order_no": order_no, "source": "external", "sale_source": "external",
        "retailer_id": "", "retailer_name": customer_name.strip() or "External sale",
        "retailer_tax_id": "", "retailer_establishment": "",
        "supplier_id": owner_id, "warehouse_id": selected_warehouse_id,
        "supplier_name": supplier.get("business_name") or supplier.get("name", ""),
        "supplier_tax_id": supplier.get("identification_number", ""),
        "items": items, "total": total, "service_fee": 0, "fee_payer": "", "fee_type": "", "fee_value": 0,
        "status": "Delivered", "delivered_at": now, "delivery_address": "",
        "notes": "", "delivery_window": "", "payment_method": "external",
        "amount_paid": total, "payment_entries": [], "payment_status": "External",
        "external_order": True, "is_external": True,
        "external_order_source": source_system or "api",
        "timeline": [{"status": "Delivered", "at": now}],
        "created_at": now, "updated_at": now,
    }
    if external_ref:
        order["external_ref"] = external_ref
    await db.orders.insert_one(dict(order))
    return {**clean(order), "duplicate": False}


@api.post("/orders/external")
@api.post("/external-orders/sync")
async def sync_external_sale(
    body: ExternalSaleSyncIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    """Record a sale made outside the app (manual entry / ERP) and deduct central stock immediately."""
    require_supplier_permission(user, "orders")
    owner_id = supplier_owner_id(user)
    selected = await supplier_warehouse_id(user, warehouse_id)
    return await record_external_sale(
        user, owner_id, body.customer_name, body.items, body.external_ref, body.source_system, selected,
    )


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def api_key_supplier(request: Request) -> dict:
    key = (request.headers.get("x-api-key") or "").strip()
    if not key:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer ") and auth[7:].strip().startswith("dk_"):
            key = auth[7:].strip()
    if not key.startswith("dk_"):
        raise HTTPException(401, "Missing or invalid API key.")
    record = await db.api_keys.find_one({"key_hash": hash_api_key(key)}, {"_id": 0})
    if record:
        await db.api_keys.update_one({"id": record["id"]}, {"$set": {"last_used_at": now_iso()}})
    supplier = await db.users.find_one(
        {"id": record["supplier_id"], "role": "supplier"}, {"_id": 0, "password_hash": 0},
    ) if record else None
    if not supplier or supplier.get("status") in ("blocked", "suspended", "rejected"):
        raise HTTPException(401, "Missing or invalid API key.")
    return supplier


@api.post("/v1/sync/external-sale")
async def erp_sync_external_sale(body: ErpSaleIn, supplier: dict = Depends(api_key_supplier)):
    """Webhook for external ERPs (FINA, Oris, scripts). Authenticated by the distributor's API key."""
    lines = [ExternalSaleLine(product_id=i.productId, quantity=i.quantity, unit_price=i.price) for i in body.items]
    return await record_external_sale(
        supplier, supplier["id"], body.storeName, lines, body.externalRef, body.sourceSystem or "erp", None,
    )


def _integration_info(record: Optional[dict]) -> dict:
    return {
        "has_key": bool(record),
        "key_prefix": (record or {}).get("prefix", ""),
        "created_at": (record or {}).get("created_at"),
        "last_used_at": (record or {}).get("last_used_at"),
        "webhook_path": "/api/v1/sync/external-sale",
    }


def _require_integration_owner(user: dict) -> None:
    if user.get("role") != "supplier" or user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can manage API keys.")


@api.get("/supplier/integrations")
async def get_supplier_integrations(user: dict = Depends(require_role("supplier"))):
    _require_integration_owner(user)
    return _integration_info(await db.api_keys.find_one({"supplier_id": user["id"]}, {"_id": 0}))


@api.post("/supplier/integrations/api-key")
async def rotate_supplier_api_key(user: dict = Depends(require_role("supplier"))):
    """Generate (or replace) the API key. The full key is returned only once; only its hash is stored."""
    _require_integration_owner(user)
    key = "dk_" + secrets.token_urlsafe(32)
    record = {"id": str(uuid.uuid4()), "supplier_id": user["id"], "key_hash": hash_api_key(key),
              "prefix": key[:10], "created_at": now_iso()}
    await db.api_keys.delete_many({"supplier_id": user["id"]})
    await db.api_keys.insert_one(dict(record))
    return {**_integration_info(record), "api_key": key}


@api.delete("/supplier/integrations/api-key")
async def revoke_supplier_api_key(user: dict = Depends(require_role("supplier"))):
    _require_integration_owner(user)
    await db.api_keys.delete_many({"supplier_id": user["id"]})
    return {"has_key": False}


@api.post("/inventory/sync")
async def sync_inventory(
    body: InventorySyncIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    """Set (default) or add (restock) product quantities pushed from an external ERP / spreadsheet import."""
    require_supplier_permission(user, "inventory")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    warehouse_collection = getattr(db, "supplier_warehouses", None)
    if not selected_warehouse_id and warehouse_collection is not None:
        default = await warehouse_collection.find_one(
            {"supplier_id": owner_id, "active": True, "is_default": True}, {"_id": 0, "id": 1},
        )
        selected_warehouse_id = default["id"] if default else None
    inventory = getattr(db, "warehouse_inventory", None)
    use_warehouse = bool(selected_warehouse_id and inventory is not None)

    updated, not_found = [], []
    for index, line in enumerate(body.items):
        product = await _find_supplier_product(owner_id, line)
        if not product:
            not_found.append(index)
            continue
        if use_warehouse:
            key = {"supplier_id": owner_id, "product_id": product["id"], "warehouse_id": selected_warehouse_id}
            current_doc = await inventory.find_one(key, {"_id": 0, "stock": 1})
            current = int(current_doc.get("stock", 0) or 0) if current_doc else int(product.get("stock", 0) or 0)
        else:
            current = int(product.get("stock", 0) or 0)
        inventory_warehouse = selected_warehouse_id if use_warehouse else None
        if body.mode == "set":
            new_stock = line.quantity
            await set_physical_stock(owner_id, product["id"], inventory_warehouse, new_stock)
        else:
            collection, key = _inventory_target(owner_id, product["id"], inventory_warehouse)
            if use_warehouse:
                await collection.update_one(
                    key, {"$setOnInsert": {"id": str(uuid.uuid4()), **key, "stock": current}},
                    upsert=True,
                )
            result = await collection.find_one_and_update(
                key, {"$inc": {"stock": line.quantity}, "$set": {"updated_at": now_iso()}},
                return_document=ReturnDocument.AFTER,
            )
            if not result:
                raise HTTPException(409, "Inventory record could not be updated.")
            new_stock = int(result["stock"])
            current = new_stock - line.quantity
        movements = getattr(db, "inventory_movements", None)
        if movements is not None:
            await movements.insert_one({
                "id": str(uuid.uuid4()), "type": "sync_" + body.mode, "sale_source": None,
                "reference": body.source_system, "supplier_id": owner_id, "product_id": product["id"],
                "warehouse_id": selected_warehouse_id if use_warehouse else None,
                "quantity": new_stock - current, "created_at": now_iso(),
            })
        updated.append({"index": index, "product_id": product["id"], "name": product.get("name", ""),
                        "previous_stock": current, "stock": new_stock})
    return {"mode": body.mode, "source_system": body.source_system, "updated": updated,
            "updated_count": len(updated), "not_found": not_found}


_geocode_lock = asyncio.Lock()
_last_geocode_at = 0.0


async def _geocode_address(address: str) -> dict:
    global _last_geocode_at
    async with _geocode_lock:
        wait_seconds = 1.05 - (time.monotonic() - _last_geocode_at)
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        try:
            async with httpx.AsyncClient(timeout=15, headers={
                "User-Agent": "DistroLogistics/1.0",
                "Accept-Language": "ka,en",
            }) as http:
                response = await http.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={"q": address, "format": "jsonv2", "limit": 1, "countrycodes": "ge"},
                )
                response.raise_for_status()
                results = response.json()
        except (httpx.HTTPError, ValueError) as error:
            logger.exception("OpenStreetMap geocoding request failed")
            raise HTTPException(502, "Address lookup is temporarily unavailable. Please try again.")
        finally:
            _last_geocode_at = time.monotonic()
        if not isinstance(results, list) or not results:
            raise HTTPException(422, "Could not locate an address. Add a clearer street address and city.")
        try:
            return {"lat": float(results[0]["lat"]), "lon": float(results[0]["lon"])}
        except (KeyError, TypeError, ValueError) as error:
            logger.exception("OpenStreetMap returned invalid geocoding coordinates")
            raise HTTPException(502, "Address lookup returned invalid coordinates.") from error


async def _nominatim_request(path: str, params: dict):
    global _last_geocode_at
    async with _geocode_lock:
        wait_seconds = 1.05 - (time.monotonic() - _last_geocode_at)
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        try:
            async with httpx.AsyncClient(timeout=15, headers={
                "User-Agent": "DistroLogistics/1.0", "Accept-Language": "ka,en",
            }) as http:
                response = await http.get(f"https://nominatim.openstreetmap.org/{path}", params=params)
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError) as error:
            logger.exception("OpenStreetMap %s request failed", path)
            raise HTTPException(502, "Address lookup is temporarily unavailable. Please try again.") from error
        finally:
            _last_geocode_at = time.monotonic()


def _nominatim_address(result: dict) -> dict:
    details = result.get("address") if isinstance(result.get("address"), dict) else {}
    road = (details.get("road") or details.get("pedestrian") or details.get("residential")
            or details.get("footway") or "").strip()
    number = str(details.get("house_number") or "").strip()
    street = ", ".join(part for part in (road, number) if part)
    neighborhood = str(
        details.get("neighbourhood") or details.get("suburb") or details.get("city_district")
        or details.get("quarter") or details.get("district") or ""
    ).strip()
    city = (details.get("city") or details.get("town") or details.get("village")
            or details.get("municipality") or details.get("county") or "").strip()
    street = street or str(result.get("name") or result.get("display_name") or "").split(",")[0].strip()
    address_parts = []
    for part in (street, neighborhood):
        if part and part.casefold() not in {value.casefold() for value in address_parts}:
            address_parts.append(part)
    address = ", ".join(address_parts)
    label_parts = []
    for part in (address, city):
        if part and part.casefold() not in {value.casefold() for value in label_parts}:
            label_parts.append(part)
    return {
        "address": address,
        "neighborhood": neighborhood,
        "city": city,
        "label": ", ".join(label_parts) or str(result.get("display_name") or ""),
    }


@api.get("/addresses/search")
async def search_addresses(
    query: str = Query(min_length=3, max_length=200),
    user: dict = Depends(require_role("retailer", "supplier")),
):
    results = await _nominatim_request("search", {
        "q": query, "format": "jsonv2", "addressdetails": 1,
        "limit": 6, "countrycodes": "ge",
    })
    if not isinstance(results, list):
        raise HTTPException(502, "Address search returned invalid results.")
    suggestions = []
    for result in results:
        try:
            coordinates = {"lat": float(result["lat"]), "lng": float(result["lon"])}
        except (KeyError, TypeError, ValueError):
            continue
        suggestions.append({**_nominatim_address(result), **coordinates})
    return suggestions


@api.get("/addresses/reverse")
async def reverse_geocode_address(
    lat: float = Query(ge=-90, le=90), lng: float = Query(ge=-180, le=180),
    user: dict = Depends(require_role("retailer", "supplier")),
):
    result = await _nominatim_request("reverse", {
        "lat": lat, "lon": lng, "format": "jsonv2", "addressdetails": 1,
    })
    if not isinstance(result, dict) or result.get("error"):
        raise HTTPException(422, "No street address was found for this location.")
    return {**_nominatim_address(result), "lat": lat, "lng": lng}


async def _geocode_delivery_stops(active_orders: List[dict], warehouse: dict, supplier_id: str) -> tuple:
    stops, unrouted_stops = [], []
    for order in active_orders:
        coordinates = _saved_route_coordinates(order)
        if not coordinates and order.get("branch_id") and order.get("retailer_id"):
            branch = await db.store_branches.find_one({
                "id": order["branch_id"], "retailer_id": order["retailer_id"], "active": True,
            }, {"_id": 0, "lat": 1, "lng": 1, "route_coordinates": 1, "address": 1})
            coordinates = _saved_route_coordinates(branch)
            if coordinates:
                order["route_coordinates"] = coordinates
                await db.orders.update_one({"id": order["id"], "supplier_id": supplier_id}, {
                    "$set": {"route_coordinates": coordinates, "route_address": (branch.get("address") or "")}
                })
        if not coordinates:
            order_no = order.get("order_no", order.get("id", ""))
            logger.warning("Skipping delivery stop %s: saved map coordinates are missing.", order_no)
            unrouted_stops.append({
                "order_id": order["id"], "order_no": order_no,
                "retailer_name": order.get("retailer_name", ""),
                "address": order.get("delivery_address", ""),
                "reason": "coordinates_missing",
            })
            continue
        stops.append({
            "order_id": order["id"],
            "order_no": order.get("order_no", ""),
            "retailer_name": order.get("retailer_name", ""),
            "address": order.get("delivery_address", ""),
            "delivery_window": order.get("delivery_window", ""),
            "status": order.get("status", ""),
            "is_external": bool(order.get("external_order") or order.get("is_external")),
            "lat": coordinates["lat"], "lon": coordinates["lon"],
        })
    return stops, unrouted_stops


@api.post("/delivery-routes/optimize")
async def optimize_delivery_route(
    body: DeliveryRouteIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if not selected_warehouse_id:
        raise HTTPException(400, "Select a warehouse before optimizing a delivery route.")
    if (body.origin_lat is None) != (body.origin_lon is None):
        raise HTTPException(400, "Both current-location coordinates are required.")

    active_order_query = {
        "supplier_id": owner_id,
        "warehouse_id": selected_warehouse_id,
        "status": {"$in": ["Processing", "In Transit"]},
        "$or": [{"payment_method": {"$nin": ["tbc", "bog"]}}, {"payment_status": "Succeeded"}],
    }
    if body.order_ids:
        if len(set(body.order_ids)) != len(body.order_ids):
            raise HTTPException(400, "Delivery IDs must be unique.")
        active_order_query["id"] = {"$in": body.order_ids}
    active_orders = await db.orders.find(active_order_query, {"_id": 0}).sort("created_at", 1).to_list(50)
    if body.order_ids and {order["id"] for order in active_orders} != set(body.order_ids):
        raise HTTPException(400, "One or more selected orders are not eligible for delivery routing.")
    if len(set(body.replace_route_ids)) != len(body.replace_route_ids):
        raise HTTPException(400, "Route IDs to replace must be unique.")
    if body.replace_route_ids:
        routes_to_replace = await db.delivery_routes.find({
            "id": {"$in": body.replace_route_ids},
            "supplier_id": owner_id, "warehouse_id": selected_warehouse_id,
            "status": "assigned",
        }, {"_id": 0, "id": 1, "stops.order_id": 1}).to_list(100)
        if {route["id"] for route in routes_to_replace} != set(body.replace_route_ids):
            raise HTTPException(409, "One or more scheduled routes to combine were not found.")
        replaced_order_ids = {
            stop["order_id"]
            for saved_route in routes_to_replace
            for stop in saved_route.get("stops", [])
        }
        active_replaced_orders = await db.orders.find({
            "id": {"$in": list(replaced_order_ids)},
            "supplier_id": owner_id, "warehouse_id": selected_warehouse_id,
            "status": {"$in": ["Processing", "In Transit"]},
            "$or": [{"payment_method": {"$nin": ["tbc", "bog"]}}, {"payment_status": "Succeeded"}],
        }, {"_id": 0, "id": 1}).to_list(24)
        active_replaced_order_ids = {order["id"] for order in active_replaced_orders}
        if not active_replaced_order_ids.issubset(set(body.order_ids or [])):
            raise HTTPException(400, "The combined route must keep every active delivery from the selected scheduled routes.")
    existing_routes = await db.delivery_routes.find(
        {
            "supplier_id": owner_id, "warehouse_id": selected_warehouse_id,
            "status": "assigned",
            "id": {"$nin": body.replace_route_ids},
        },
        {"_id": 0, "stops.order_id": 1},
    ).to_list(100)
    reserved_order_ids = {
        stop["order_id"]
        for saved_route in existing_routes
        for stop in saved_route.get("stops", [])
    }
    active_orders = [order for order in active_orders if order["id"] not in reserved_order_ids]
    if not active_orders:
        raise HTTPException(404, "There are no unassigned active deliveries to route.")
    if len(active_orders) > 24:
        raise HTTPException(400, "Route optimization supports up to 24 active stops at a time.")

    warehouse = await db.supplier_warehouses.find_one(
        {"id": selected_warehouse_id, "supplier_id": owner_id}, {"_id": 0},
    ) or {}
    if body.origin_lat is not None and body.origin_lon is not None:
        if not (-90 <= body.origin_lat <= 90 and -180 <= body.origin_lon <= 180):
            raise HTTPException(422, "Current-location coordinates are out of range.")
        origin = {"lat": body.origin_lat, "lon": body.origin_lon}
    else:
        origin = _saved_route_coordinates(warehouse)
        if not origin:
            raise HTTPException(409, "Pin the selected warehouse on the map or share your current location.")

    stops, unrouted_stops = await _geocode_delivery_stops(active_orders, warehouse, owner_id)
    if not stops:
        raise HTTPException(422, "No delivery addresses could be located. Check the selected orders and try again.")

    coordinates = [f"{origin['lon']},{origin['lat']}"] + [f"{stop['lon']},{stop['lat']}" for stop in stops]
    coordinate_path = ";".join(coordinates)
    try:
        async with httpx.AsyncClient(timeout=45) as http:
            response = await http.get(
                f"https://router.project-osrm.org/trip/v1/driving/{coordinate_path}",
                params={
                    "source": "first", "destination": "any", "roundtrip": "false",
                    "overview": "full", "geometries": "geojson", "steps": "false",
                },
                headers={"User-Agent": "DistroLogistics/1.0"},
            )
            response.raise_for_status()
            route_result = response.json()
    except (httpx.HTTPError, ValueError):
        logger.exception("OpenStreetMap route optimization request failed")
        raise HTTPException(502, "Driving route optimization is temporarily unavailable. Please try again.")

    try:
        trip = route_result["trips"][0]
        geometry = trip["geometry"]["coordinates"]
        waypoints = route_result["waypoints"]
        if len(waypoints) != len(stops) + 1 or not geometry:
            raise ValueError("Route result does not include every requested stop.")
        ordered_stops = sequence_stops(stops, waypoints)
        route = {
            "id": str(uuid.uuid4()),
            "supplier_id": owner_id, "warehouse_id": selected_warehouse_id,
            "supplier_name": user.get("business_name") or user.get("name", ""),
            "origin": origin,
            "stops": ordered_stops,
            "unrouted_stops": unrouted_stops,
            "geometry": geometry,
            "distance_meters": round(float(trip["distance"])),
            "duration_seconds": round(float(trip["duration"])),
            "provider": "OpenStreetMap / OSRM",
            "status": "draft",
            "driver_name": "",
            "driver_phone": "",
            "scheduled_at": "",
            "share_token_hash": "",
            "share_expires_at": "",
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        await db.delivery_routes.insert_one(dict(route))
        return {key: value for key, value in route.items() if key != "share_token_hash"}
    except (KeyError, IndexError, TypeError, ValueError) as error:
        logger.exception("OpenStreetMap returned an invalid optimized route")
        raise HTTPException(502, "The routing service returned an invalid route. Please try again.") from error


@api.get("/drivers")
async def list_supplier_drivers(
    warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "drivers")
    owner_id = supplier_owner_id(user)
    query = {"supplier_id": owner_id}
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_warehouse_id:
        query["warehouse_id"] = selected_warehouse_id
    return await db.drivers.find(query, {"_id": 0}).sort("name", 1).to_list(250)


@api.post("/drivers")
async def create_supplier_driver(
    body: DriverIn, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "drivers")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if not selected_warehouse_id:
        warehouse = await db.supplier_warehouses.find_one(
            {"supplier_id": owner_id, "active": True, "is_default": True}, {"_id": 0, "id": 1},
        )
        selected_warehouse_id = warehouse["id"] if warehouse else None
    driver = {
        "id": str(uuid.uuid4()),
        "supplier_id": owner_id, "warehouse_id": selected_warehouse_id,
        "name": body.name,
        "phone": body.phone,
        "vehicle_plate": body.vehicle_plate,
        "personal_id": body.personal_id.strip(),
        "transport_type": body.transport_type.strip(),
        "working_days": body.working_days,
        "active": body.active,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    await db.drivers.insert_one(dict(driver))
    return driver


@api.put("/drivers/{driver_id}")
async def update_supplier_driver(
    driver_id: str,
    body: DriverIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "drivers")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    driver_query = {"id": driver_id, "supplier_id": owner_id}
    if selected_warehouse_id:
        driver_query["warehouse_id"] = selected_warehouse_id
    result = await db.drivers.update_one(
        driver_query,
        {"$set": {
            "name": body.name,
            "phone": body.phone,
            "vehicle_plate": body.vehicle_plate,
            "personal_id": body.personal_id.strip(),
            "transport_type": body.transport_type.strip(),
            "working_days": body.working_days,
            "active": body.active,
            "updated_at": now_iso(),
        }},
    )
    if not result.matched_count:
        raise HTTPException(404, "Driver not found.")
    return await db.drivers.find_one(driver_query, {"_id": 0})


@api.delete("/drivers/{driver_id}")
async def delete_supplier_driver(
    driver_id: str, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "drivers")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    driver_query = {"id": driver_id, "supplier_id": owner_id}
    if selected_warehouse_id:
        driver_query["warehouse_id"] = selected_warehouse_id
    existing = await db.drivers.find_one(driver_query, {"_id": 0})
    if not existing:
        raise HTTPException(404, "Driver not found.")
    assigned = await db.delivery_routes.find_one({
        "supplier_id": owner_id, "driver_id": driver_id, "status": "assigned",
        "scheduled_at": {"$gte": now_iso()},
    }, {"_id": 0, "id": 1})
    if assigned:
        raise HTTPException(409, "Driver has a scheduled route. Reassign or remove that route first.")
    await db.drivers.delete_one(driver_query)
    return {"ok": True}


@api.get("/delivery-routes")
async def list_delivery_routes(
    warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    query = {"supplier_id": owner_id, "status": {"$in": ["draft", "assigned"]}}
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_warehouse_id:
        query["warehouse_id"] = selected_warehouse_id
    routes = await db.delivery_routes.find(
        query, {"_id": 0, "share_token_hash": 0},
    ).sort("updated_at", -1).to_list(100)
    active_routes = []
    for route in routes:
        if route.get("status") == "assigned" and await _complete_route_if_finished(route):
            continue
        active_routes.append(route)
    return active_routes


@api.get("/delivery-routes/history")
async def list_completed_delivery_routes(
    warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    query = {"supplier_id": owner_id, "status": "completed"}
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_warehouse_id:
        query["warehouse_id"] = selected_warehouse_id
    return await db.delivery_routes.find(
        query, {"_id": 0, "share_token_hash": 0},
    ).sort("completed_at", -1).to_list(100)


@api.get("/delivery-routes/{route_id}/orders/{order_id}")
async def delivery_route_order_details(
    route_id: str, order_id: str, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    route_query = {"id": route_id, "supplier_id": owner_id}
    if selected_warehouse_id:
        route_query["warehouse_id"] = selected_warehouse_id
    route = await db.delivery_routes.find_one(route_query, {"_id": 0, "stops": 1})
    if not route or not any(stop.get("order_id") == order_id for stop in route.get("stops", [])):
        raise HTTPException(404, "Order is not part of this delivery route.")

    order_query = {"id": order_id, "supplier_id": owner_id}
    if route.get("warehouse_id"):
        order_query["warehouse_id"] = route["warehouse_id"]
    order = await db.orders.find_one(order_query, {
        "_id": 0, "id": 1, "order_no": 1, "retailer_name": 1,
        "status": 1, "total": 1, "items": 1,
    })
    if not order:
        raise HTTPException(404, "Order not found.")

    items = []
    for item in order.get("items", []):
        quantity = item.get("quantity", 0)
        unit_price = moneylib.q(item.get("unit_price", 0))
        items.append({
            "name": item.get("name") or item.get("product_name") or "",
            "quantity": quantity,
            "unit_price": moneylib.as_json(unit_price),
            "line_total": moneylib.as_json(moneylib.q(moneylib.dec(quantity) * unit_price)),
        })
    return {
        "order_id": order["id"], "order_no": order.get("order_no", order["id"]),
        "retailer_name": order.get("retailer_name", ""), "status": order.get("status", ""),
        "total": moneylib.as_json(moneylib.q(order.get("total", 0))), "items": items,
    }


async def _supplier_live_driver_snapshot(supplier_id: str, warehouse_id: Optional[str] = None) -> List[dict]:
    query = {"supplier_id": supplier_id, "status": "assigned", "tracking_active": True}
    if warehouse_id:
        query["warehouse_id"] = warehouse_id
    routes = await db.delivery_routes.find(query, {"_id": 0, "share_token_hash": 0}).to_list(250)
    order_ids = list({
        stop.get("order_id")
        for route in routes
        for stop in route.get("stops", [])
        if stop.get("order_id")
    })
    all_route_orders = await db.orders.find({
        "id": {"$in": order_ids}, "supplier_id": supplier_id,
    }, {"_id": 0, "id": 1, "order_no": 1, "retailer_name": 1, "status": 1, "total": 1}).to_list(len(order_ids) or 1) if order_ids else []
    orders_by_id = {order["id"]: order for order in all_route_orders}
    live_drivers = []
    for route in routes:
        route_order_ids = [stop.get("order_id") for stop in route.get("stops", []) if stop.get("order_id")]
        route_orders_by_id = {order_id: orders_by_id[order_id] for order_id in route_order_ids if order_id in orders_by_id}
        route_orders = [order for order in route_orders_by_id.values() if order.get("status") == "In Transit"]
        deliveries = [
            {
                "order_id": stop.get("order_id"),
                "order_no": route_orders_by_id.get(stop.get("order_id"), {}).get("order_no", stop.get("order_no", "")),
                "retailer_name": route_orders_by_id.get(stop.get("order_id"), {}).get("retailer_name", stop.get("retailer_name", "")),
                "status": route_orders_by_id.get(stop.get("order_id"), {}).get("status", stop.get("status", "")),
                "total": route_orders_by_id.get(stop.get("order_id"), {}).get("total", 0),
                "sequence": stop.get("sequence", 0),
                "lat": stop.get("lat"),
                "lon": stop.get("lon"),
            }
            for stop in route.get("stops", [])
            if stop.get("order_id") in route_orders_by_id
        ]
        pending_deliveries = [
            delivery for delivery in deliveries
            if delivery["status"] in {"Processing", "In Transit"}
        ]
        if not deliveries:
            continue
        live_drivers.append({
            "route_id": route["id"], "driver_id": route.get("driver_id"),
            "driver_name": route.get("driver_name", ""), "driver_phone": route.get("driver_phone", ""),
            "warehouse_id": route.get("warehouse_id"), "driver_location": route.get("driver_location"),
            "tracking_active": True,
            "location_updated_at": (route.get("driver_location") or {}).get("recorded_at"),
            "geometry": route.get("geometry", []),
            "orders": route_orders,
            "deliveries": deliveries,
            "total_deliveries": len(deliveries),
            "completed_deliveries": sum(delivery["status"] == "Delivered" for delivery in deliveries),
            "remaining_deliveries": len(pending_deliveries),
            "next_stop": pending_deliveries[0] if pending_deliveries else None,
        })

    driver_collection = getattr(db, "drivers", None)
    if driver_collection is not None:
        driver_query = {"supplier_id": supplier_id}
        if warehouse_id:
            driver_query["warehouse_id"] = warehouse_id
        registered_drivers = await driver_collection.find(driver_query, {"_id": 0}).to_list(500)
        live_driver_ids = {driver.get("driver_id") for driver in live_drivers}
        for driver in registered_drivers:
            if driver.get("id") in live_driver_ids:
                continue
            live_drivers.append({
                "route_id": None,
                "driver_id": driver.get("id"),
                "driver_name": driver.get("name", ""),
                "driver_phone": driver.get("phone", ""),
                "warehouse_id": driver.get("warehouse_id"),
                "driver_location": None,
                "location_updated_at": None,
                "geometry": [],
                "orders": [],
                "deliveries": [],
                "total_deliveries": 0,
                "completed_deliveries": 0,
                "remaining_deliveries": 0,
                "next_stop": None,
                "tracking_active": False,
            })
    return live_drivers


@api.get("/supplier/live-drivers")
async def list_live_supplier_drivers(
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    return {"drivers": await _supplier_live_driver_snapshot(supplier_owner_id(user), selected_warehouse_id)}


@app.websocket("/ws/supplier/live-drivers")
async def supplier_live_driver_socket(websocket: WebSocket):
    await websocket.accept()
    user = await authenticate_websocket(websocket)
    if not user:
        return
    if user.get("role") != "supplier":
        await websocket.close(code=1008, reason="Distributor account required")
        return
    try:
        require_supplier_permission(user, "routes")
        requested_warehouse = websocket.query_params.get("warehouse_id")
        warehouse_id = await supplier_warehouse_id(user, requested_warehouse)
    except HTTPException:
        await websocket.close(code=1008, reason="Route access denied")
        return
    supplier_id = supplier_owner_id(user)
    await websocket.send_json({
        "type": "snapshot",
        "drivers": await _supplier_live_driver_snapshot(supplier_id, warehouse_id),
    })
    location_sockets.connect_supplier(supplier_id, warehouse_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        location_sockets.disconnect_supplier(supplier_id, websocket)


@api.put("/delivery-routes/{route_id}/live-plan")
async def update_active_delivery_route_plan(
    route_id: str,
    body: LiveRouteReplanIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    route_query = {"id": route_id, "supplier_id": owner_id, "status": "assigned", "tracking_active": True}
    if selected_warehouse_id:
        route_query["warehouse_id"] = selected_warehouse_id
    route = await db.delivery_routes.find_one(route_query, {"_id": 0, "share_token_hash": 0})
    if not route or not route.get("started_at"):
        raise HTTPException(404, "Active tracked route not found.")

    route_stops = route.get("stops", [])
    route_order_ids = [stop.get("order_id") for stop in route_stops if stop.get("order_id")]
    route_orders = await db.orders.find({
        "id": {"$in": route_order_ids}, "supplier_id": owner_id,
    }, {"_id": 0, "id": 1, "order_no": 1, "retailer_name": 1, "status": 1, "total": 1}).to_list(24)
    orders_by_id = {order["id"]: order for order in route_orders}
    pending_ids = {
        order_id for order_id, order in orders_by_id.items()
        if order.get("status") in {"Processing", "In Transit"}
    }
    requested_order = body.traffic_route.stop_order
    if len(requested_order) != len(pending_ids) or set(requested_order) != pending_ids:
        raise HTTPException(409, "The replanned route must include every remaining delivery exactly once.")

    stops_by_id = {stop.get("order_id"): stop for stop in route_stops}
    completed_stops = []
    for stop in route_stops:
        order = orders_by_id.get(stop.get("order_id"), {})
        if stop.get("order_id") not in pending_ids:
            completed_stops.append({
                **stop,
                "sequence": len(completed_stops) + 1,
                "status": order.get("status", stop.get("status", "")),
            })
    reordered_pending = [
        {
            **stops_by_id[order_id],
            "sequence": sequence,
            "status": orders_by_id[order_id].get("status", ""),
        }
        for sequence, order_id in enumerate(requested_order, start=len(completed_stops) + 1)
    ]
    updated = {
        "origin": {"lat": body.origin_lat, "lon": body.origin_lon},
        "stops": [*completed_stops, *reordered_pending],
        "geometry": [list(point) for point in body.traffic_route.geometry],
        "distance_meters": body.traffic_route.distance_meters,
        "duration_seconds": body.traffic_route.duration_seconds,
        "provider": "Google Maps · Live traffic",
        "traffic_aware": True,
        "updated_at": now_iso(),
    }
    result = await db.delivery_routes.update_one(route_query, {"$set": updated})
    if result.modified_count != 1:
        raise HTTPException(409, "The active route changed while it was being replanned. Refresh and retry.")

    deliveries = [
        {
            "order_id": stop["order_id"],
            "order_no": orders_by_id.get(stop["order_id"], {}).get("order_no", stop.get("order_no", "")),
            "retailer_name": orders_by_id.get(stop["order_id"], {}).get("retailer_name", stop.get("retailer_name", "")),
            "status": orders_by_id.get(stop["order_id"], {}).get("status", stop.get("status", "")),
            "total": orders_by_id.get(stop["order_id"], {}).get("total", 0),
            "sequence": stop.get("sequence", 0),
            "lat": stop.get("lat"),
            "lon": stop.get("lon"),
        }
        for stop in updated["stops"]
        if stop.get("order_id") in orders_by_id
    ]
    await location_sockets.broadcast_supplier(owner_id, route.get("warehouse_id"), {
        "type": "route_updated", "route_id": route_id,
        "origin": updated["origin"], "geometry": updated["geometry"],
        "deliveries": deliveries, "total_deliveries": len(deliveries),
        "completed_deliveries": sum(delivery["status"] == "Delivered" for delivery in deliveries),
        "remaining_deliveries": len(pending_ids),
    })
    return {**route, **updated}


@api.post("/delivery-routes/{route_id}/reorder")
async def reorder_delivery_route_stops(
    route_id: str,
    body: RouteStopOrderIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    route_query = {"id": route_id, "supplier_id": owner_id}
    if selected_warehouse_id:
        route_query["warehouse_id"] = selected_warehouse_id
    route = await db.delivery_routes.find_one(route_query, {"_id": 0})
    if not route:
        raise HTTPException(404, "Delivery route not found.")

    stops_by_id = {stop.get("order_id"): stop for stop in route.get("stops", [])}
    if len(body.stop_order) != len(stops_by_id) or set(body.stop_order) != set(stops_by_id):
        raise HTTPException(400, "Stop order must include every route delivery exactly once.")
    ordered_stops = [
        {**stops_by_id[order_id], "sequence": sequence}
        for sequence, order_id in enumerate(body.stop_order, start=1)
    ]
    coordinates = [route["origin"], *ordered_stops]
    coordinate_path = ";".join(f"{point['lon']},{point['lat']}" for point in coordinates)
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            response = await http.get(
                f"https://router.project-osrm.org/route/v1/driving/{coordinate_path}",
                params={"overview": "full", "geometries": "geojson", "steps": "false"},
                headers={"User-Agent": "DistroLogistics/1.0"},
            )
            response.raise_for_status()
            route_result = response.json()
        optimized = route_result["routes"][0]
        geometry = optimized["geometry"]["coordinates"]
        if not geometry:
            raise ValueError("Route result does not include geometry.")
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as error:
        logger.exception("OpenStreetMap failed to recalculate reordered delivery stops")
        raise HTTPException(502, "Could not recalculate the route in the selected stop order.") from error

    updated = {
        "stops": ordered_stops,
        "geometry": geometry,
        "distance_meters": round(float(optimized["distance"])),
        "duration_seconds": round(float(optimized["duration"])),
        "provider": "OpenStreetMap / OSRM",
        "traffic_aware": False,
        "share_token_hash": "",
        "share_expires_at": "",
        "updated_at": now_iso(),
    }
    result = await db.delivery_routes.update_one(route_query, {"$set": updated})
    if result.modified_count != 1:
        raise HTTPException(409, "Route changed while its stops were being reordered. Refresh and try again.")
    return {**route, **updated}


@api.put("/delivery-routes/{route_id}/assignment")
async def assign_delivery_route(
    route_id: str,
    body: RouteAssignmentIn,
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    route_query = {"id": route_id, "supplier_id": owner_id}
    if selected_warehouse_id:
        route_query["warehouse_id"] = selected_warehouse_id
    route = await db.delivery_routes.find_one(
        route_query, {"_id": 0},
    )
    if not route:
        raise HTTPException(404, "Delivery route not found.")

    replace_route_ids = body.replace_route_ids
    if len(set(replace_route_ids)) != len(replace_route_ids) or route_id in replace_route_ids:
        raise HTTPException(400, "Route IDs to replace must be unique and cannot include the new route.")
    routes_to_replace = []
    if replace_route_ids:
        routes_to_replace = await db.delivery_routes.find({
            "id": {"$in": replace_route_ids},
            "supplier_id": owner_id, "warehouse_id": route.get("warehouse_id"),
            "status": "assigned",
        }, {"_id": 0, "id": 1, "driver_id": 1, "scheduled_at": 1, "stops.order_id": 1}).to_list(100)
        if {saved_route["id"] for saved_route in routes_to_replace} != set(replace_route_ids):
            raise HTTPException(409, "One or more scheduled routes to combine were not found.")
        georgia_tz = ZoneInfo("Asia/Tbilisi")
        scheduled_day = body.scheduled_at.astimezone(georgia_tz).date()
        if any(
            saved_route.get("driver_id") != body.driver_id
            or datetime.fromisoformat(saved_route["scheduled_at"]).astimezone(georgia_tz).date() != scheduled_day
            for saved_route in routes_to_replace
        ):
            raise HTTPException(409, "Only routes for the same driver and scheduled date can be combined.")

    route_order_ids = [stop["order_id"] for stop in route.get("stops", [])]
    eligible_orders = await db.orders.find({
        "id": {"$in": route_order_ids},
        "supplier_id": owner_id, "warehouse_id": route.get("warehouse_id"),
        "status": {"$in": ["Processing", "In Transit"]},
        "$or": [{"payment_method": {"$nin": ["tbc", "bog"]}}, {"payment_status": "Succeeded"}],
    }, {"_id": 0, "id": 1}).to_list(24)
    eligible_order_ids = {order["id"] for order in eligible_orders}
    if eligible_order_ids != set(route_order_ids):
        raise HTTPException(409, "One or more deliveries are no longer eligible for route assignment.")
    if routes_to_replace:
        replaced_active_order_ids = {
            stop["order_id"]
            for saved_route in routes_to_replace
            for stop in saved_route.get("stops", [])
            if stop.get("order_id") in eligible_order_ids
        }
        if not replaced_active_order_ids.issubset(set(route_order_ids)):
            raise HTTPException(400, "The combined route must keep every active delivery from the scheduled routes.")
    assigned_routes = await db.delivery_routes.find(
        {
            "supplier_id": owner_id, "warehouse_id": route.get("warehouse_id"),
            "status": "assigned",
            "id": {"$nin": [route_id, *replace_route_ids]},
        },
        {"_id": 0, "stops.order_id": 1},
    ).to_list(100)
    assigned_order_ids = {
        stop["order_id"]
        for saved_route in assigned_routes
        for stop in saved_route.get("stops", [])
    }
    if assigned_order_ids.intersection(route_order_ids):
        raise HTTPException(409, "One or more deliveries are already assigned to another route.")

    driver = await db.drivers.find_one(
        {"id": body.driver_id, "supplier_id": owner_id, "warehouse_id": route.get("warehouse_id")}, {"_id": 0},
    )
    if not driver:
        raise HTTPException(404, "Driver not found.")
    if driver.get("active", True) is False:
        raise HTTPException(409, "This driver is inactive and cannot be assigned.")
    georgia_tz = ZoneInfo("Asia/Tbilisi")
    scheduled_weekday = body.scheduled_at.astimezone(georgia_tz).isoweekday()
    if scheduled_weekday not in driver.get("working_days", [1, 2, 3, 4, 5]):
        raise HTTPException(409, "This driver is not scheduled to work on the selected weekday.")

    if body.traffic_route:
        route_stops = {stop["order_id"]: stop for stop in route["stops"]}
        if (
            len(body.traffic_route.stop_order) != len(route_stops)
            or set(body.traffic_route.stop_order) != set(route_stops)
        ):
            raise HTTPException(400, "Traffic-optimized route does not match the saved deliveries.")
        ordered_stops = [
            {**route_stops[order_id], "sequence": sequence}
            for sequence, order_id in enumerate(body.traffic_route.stop_order, start=1)
        ]
    else:
        ordered_stops = route["stops"]

    updated = {
        "stops": ordered_stops,
        "driver_id": driver["id"],
        "driver_name": driver["name"],
        "driver_phone": driver["phone"],
        "scheduled_at": body.scheduled_at.astimezone(timezone.utc).isoformat(),
        "status": "assigned",
        "provider": "Google Maps · Live traffic" if body.traffic_route else route["provider"],
        "share_token_hash": "",
        "share_expires_at": "",
        "updated_at": now_iso(),
    }
    if body.traffic_route:
        updated.update({
            "geometry": [list(point) for point in body.traffic_route.geometry],
            "distance_meters": body.traffic_route.distance_meters,
            "duration_seconds": body.traffic_route.duration_seconds,
            "traffic_aware": True,
        })
    await db.delivery_routes.update_one(route_query, {"$set": updated})
    if replace_route_ids:
        await db.delivery_routes.delete_many({
            "id": {"$in": replace_route_ids},
            "supplier_id": owner_id, "warehouse_id": route.get("warehouse_id"),
            "status": "assigned",
        })
    return {
        **{key: value for key, value in route.items() if key not in {"_id", "share_token_hash"}},
        **{key: value for key, value in updated.items() if key != "share_token_hash"},
    }


@api.post("/delivery-routes/{route_id}/dispatch")
async def dispatch_delivery_route(
    route_id: str, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    route_query = {"id": route_id, "supplier_id": owner_id, "status": "assigned"}
    if selected_warehouse_id:
        route_query["warehouse_id"] = selected_warehouse_id
    route = await db.delivery_routes.find_one(
        route_query,
        {"_id": 0, "driver_phone": 1, "driver_name": 1},
    )
    if not route:
        raise HTTPException(404, "Assigned route not found.")
    share_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    await db.delivery_routes.update_one(route_query, {"$set": {
        "share_token_hash": hashlib.sha256(share_token.encode("utf-8")).hexdigest(),
        "share_expires_at": expires_at.isoformat(),
        "updated_at": now_iso(),
    }})
    return {
        "share_token": share_token,
        "driver_name": route.get("driver_name", ""),
        "driver_phone": route["driver_phone"],
        "expires_at": expires_at.isoformat(),
    }


@api.delete("/delivery-routes/{route_id}")
async def delete_delivery_route(
    route_id: str, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    route_query = {"id": route_id, "supplier_id": owner_id}
    if selected_warehouse_id:
        route_query["warehouse_id"] = selected_warehouse_id
    result = await db.delivery_routes.delete_one(route_query)
    if not result.deleted_count:
        raise HTTPException(404, "Delivery route not found.")
    return {"ok": True}


@api.get("/delivery-routes/shared/{share_token}")
async def get_shared_delivery_route(share_token: str):
    route = await _load_shared_route(share_token, allow_completed=True)
    route_order_ids = [stop.get("order_id") for stop in route.get("stops", []) if stop.get("order_id")]
    live_orders = {
        order["id"]: order for order in await db.orders.find({
            "id": {"$in": route_order_ids}, "supplier_id": route["supplier_id"],
        }, {"_id": 0}).to_list(24)
    }
    shared_stops = []
    for stop in route.get("stops", []):
        order = live_orders.get(stop.get("order_id"), {})
        shared_stops.append({
            **stop,
            "is_external": bool(stop.get("is_external") or stop.get("external_order")
                                or order.get("external_order") or order.get("is_external")),
            "status": order.get("status", stop.get("status")),
            "total": order.get("total", 0),
            "lifecycle_status": lifecycle_status(order) if order else "",
            "items": [
                {"name": item.get("name", ""), "quantity": item.get("quantity", 0)}
                for item in order.get("items", [])
            ],
            "payment_method": order.get("payment_method", ""),
            **(order_payment_fields(order) if order else {}),
        })
    return {
        "id": route["id"],
        "supplier_name": route.get("supplier_name", ""),
        "driver_name": route.get("driver_name", ""),
        "driver_phone": route.get("driver_phone", ""),
        "scheduled_at": route.get("scheduled_at", ""),
        "origin": route["origin"],
        "stops": shared_stops,
        "geometry": route["geometry"],
        "distance_meters": route["distance_meters"],
        "duration_seconds": route["duration_seconds"],
        "provider": route["provider"],
        "status": route["status"],
        "started_at": route.get("started_at", ""),
        "completed_at": route.get("completed_at", ""),
        "tracking_active": bool(route.get("tracking_active")),
    }


async def _load_shared_route(share_token: str, allow_completed: bool = False) -> dict:
    token_hash = hashlib.sha256(share_token.encode("utf-8")).hexdigest()
    route_status = {"$in": ["assigned", "completed"]} if allow_completed else "assigned"
    route = await db.delivery_routes.find_one(
        {"share_token_hash": token_hash, "status": route_status}, {"_id": 0},
    )
    if not route:
        raise HTTPException(404, "This driver route link is invalid or has been revoked.")
    try:
        expires_at = datetime.fromisoformat(route["share_expires_at"])
    except (KeyError, TypeError, ValueError) as error:
        logger.exception("Assigned delivery route has an invalid share-link expiry")
        raise HTTPException(410, "This driver route link has expired.") from error
    if expires_at <= datetime.now(timezone.utc):
        raise HTTPException(410, "This driver route link has expired.")
    return route


async def _complete_route_if_finished(route: dict) -> bool:
    order_ids = [stop.get("order_id") for stop in route.get("stops", []) if stop.get("order_id")]
    if not order_ids:
        return False
    remaining = await db.orders.find({
        "id": {"$in": order_ids}, "supplier_id": route["supplier_id"],
        "status": {"$in": ["Processing", "In Transit"]},
    }, {"_id": 0, "id": 1}).to_list(24)
    if remaining:
        return False
    completed_at = now_iso()
    result = await db.delivery_routes.update_one(
        {"id": route["id"], "supplier_id": route["supplier_id"], "status": "assigned"},
        {"$set": {
            "status": "completed", "completed_at": completed_at,
            "tracking_active": False, "updated_at": completed_at,
        }, "$unset": {"driver_location": ""}},
    )
    if result.modified_count:
        await location_sockets.broadcast_supplier(route["supplier_id"], route.get("warehouse_id"), {
            "type": "route_completed", "route_id": route["id"],
        })
        return True
    return False


@api.post("/delivery-routes/shared/{share_token}/location")
async def update_shared_driver_location(share_token: str, body: DriverLocationIn):
    route = await _load_shared_route(share_token)
    if not route.get("tracking_active") or not route.get("started_at"):
        raise HTTPException(409, "Driver location is accepted only while the route is in progress.")
    recorded_at = now_iso()
    location = {
        "lat": body.lat, "lon": body.lon,
        "accuracy_meters": body.accuracy_meters, "recorded_at": recorded_at,
    }
    result = await db.delivery_routes.update_one(
        {"id": route["id"], "status": "assigned", "tracking_active": True},
        {"$set": {"driver_location": location, "updated_at": recorded_at}},
    )
    if result.modified_count != 1:
        raise HTTPException(409, "Route tracking is no longer active.")

    order_ids = [stop.get("order_id") for stop in route.get("stops", []) if stop.get("order_id")]
    active_orders = await db.orders.find({
        "id": {"$in": order_ids}, "supplier_id": route["supplier_id"], "status": "In Transit",
    }, {"_id": 0}).to_list(24)
    if not active_orders:
        await _complete_route_if_finished(route)
        await db.delivery_routes.update_one(
            {"id": route["id"], "status": "assigned"},
            {"$set": {"tracking_active": False}, "$unset": {"driver_location": ""}},
        )
        raise HTTPException(409, "No deliveries on this route are in transit.")

    delivered_order_ids = []
    if body.accuracy_meters is not None and body.accuracy_meters <= DELIVERY_GEOFENCE_MAX_ACCURACY_METERS:
        active_by_id = {order["id"]: order for order in active_orders}
        for stop in route.get("stops", []):
            order = active_by_id.get(stop.get("order_id"))
            if not order or not isinstance(stop.get("lat"), (int, float)) or not isinstance(stop.get("lon"), (int, float)):
                continue
            if order.get("payment_method") == "bank_transfer" and order_payment_fields(order)["paymentStatus"] != "PAID":
                continue
            if _distance_between_coordinates(body.lat, body.lon, stop["lat"], stop["lon"]) > DELIVERY_GEOFENCE_RADIUS_METERS:
                continue
            if await apply_order_status(order, "Delivered", expected_status="In Transit"):
                await sync_order_payment_fields(order["id"])
                await db.delivery_routes.update_one(
                    {"id": route["id"], "stops.order_id": order["id"]},
                    {"$set": {"stops.$.status": "Delivered", "updated_at": recorded_at}},
                )
                delivered_order_ids.append(order["id"])
                await location_sockets.broadcast_supplier(route["supplier_id"], route.get("warehouse_id"), {
                    "type": "order_status", "route_id": route["id"],
                    "order_id": order["id"], "status": "Delivered",
                })

    remaining_orders = await db.orders.find({
        "id": {"$in": order_ids}, "supplier_id": route["supplier_id"],
        "status": {"$in": ["Processing", "In Transit"]},
    }, {"_id": 0, "id": 1}).to_list(24)
    tracking_active = bool(remaining_orders)
    route_update = {"driver_location": location, "tracking_active": tracking_active, "updated_at": recorded_at}
    await db.delivery_routes.update_one({"id": route["id"], "status": "assigned"}, {"$set": route_update})

    event = {
        "type": "location", "route_id": route["id"], "driver_id": route.get("driver_id"),
        "driver_name": route.get("driver_name", ""), "driver_phone": route.get("driver_phone", ""),
        "warehouse_id": route.get("warehouse_id"), "driver_location": location,
        "geometry": route.get("geometry", []),
    }
    await location_sockets.broadcast_supplier(route["supplier_id"], route.get("warehouse_id"), event)
    for order in active_orders:
        if order.get("retailer_id"):
            await location_sockets.broadcast_order(order["id"], {
                "type": "location", "order_id": order["id"],
                "driver_name": route.get("driver_name", ""), "driver_location": location,
            })
    if not tracking_active:
        await _complete_route_if_finished(route)
    return {
        "ok": True, "recorded_at": recorded_at, "delivered_order_ids": delivered_order_ids,
        "tracking_active": tracking_active,
    }


def _distance_between_coordinates(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_meters = 6_371_000
    lat1_rad, lat2_rad = math.radians(lat1), math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_meters * math.asin(math.sqrt(haversine))


async def _store_order_tracking_data(order: dict) -> dict:
    route = await db.delivery_routes.find_one({
        "supplier_id": order["supplier_id"], "tracking_active": True,
        "stops.order_id": order["id"],
    }, {"_id": 0, "id": 1, "driver_name": 1, "driver_location": 1})
    destination = order.get("route_coordinates") or {}
    return {
        "order_id": order["id"], "status": order["status"],
        "driver_name": route.get("driver_name", "") if route else "",
        "driver_location": route.get("driver_location") if route else None,
        "destination": {"lat": destination.get("lat"), "lon": destination.get("lon")}
        if destination.get("lat") is not None and destination.get("lon") is not None else None,
    }


@api.get("/orders/{oid}/tracking")
async def get_store_order_tracking(oid: str, user: dict = Depends(require_role("retailer"))):
    owner_id = store_owner_id(user)
    order = await db.orders.find_one({"id": oid, "retailer_id": owner_id}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
    if assigned_branch_id and order.get("branch_id") != assigned_branch_id:
        raise HTTPException(404, "Order not found.")
    if order.get("status") != "In Transit":
        raise HTTPException(409, "Live tracking is available only while the order is in transit.")
    return await _store_order_tracking_data(order)


@app.websocket("/ws/orders/{order_id}/tracking")
async def store_order_tracking_socket(websocket: WebSocket, order_id: str):
    await websocket.accept()
    user = await authenticate_websocket(websocket)
    if not user:
        return
    if user.get("role") != "retailer":
        await websocket.close(code=1008, reason="Store account required")
        return
    owner_id = store_owner_id(user)
    order = await db.orders.find_one({"id": order_id, "retailer_id": owner_id}, {"_id": 0})
    assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
    if not order or (assigned_branch_id and order.get("branch_id") != assigned_branch_id):
        await websocket.close(code=1008, reason="Order access denied")
        return
    if order.get("status") != "In Transit":
        await websocket.close(code=1008, reason="Order is not in transit")
        return
    await websocket.send_json({"type": "snapshot", **await _store_order_tracking_data(order)})
    location_sockets.connect_order(order_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        location_sockets.disconnect_order(order_id, websocket)


@api.post("/delivery-routes/shared/{share_token}/start")
async def start_shared_delivery_route(share_token: str):
    route = await _load_shared_route(share_token)
    order_ids = [stop["order_id"] for stop in route.get("stops", []) if stop.get("order_id")]
    orders = await db.orders.find({
        "id": {"$in": order_ids}, "supplier_id": route["supplier_id"], "status": "Processing",
        "$or": [{"payment_method": {"$nin": ["tbc", "bog"]}}, {"payment_status": "Succeeded"}],
    }, {"_id": 0}).to_list(24)
    for order in orders:
        await apply_order_status(order, "In Transit")
    await db.delivery_routes.update_one(
        {"id": route["id"], "status": "assigned"},
        {"$set": {
            "started_at": route.get("started_at") or now_iso(),
            "tracking_active": bool(orders) or bool(route.get("tracking_active")),
        }},
    )
    if not orders and not route.get("tracking_active"):
        await _complete_route_if_finished(route)
    return {
        "in_transit": [order["id"] for order in orders],
        "tracking_active": bool(orders) or bool(route.get("tracking_active")),
    }


@api.post("/delivery-routes/shared/{share_token}/orders/{oid}/deliver")
async def deliver_shared_route_order(share_token: str, oid: str, body: DriverDeliverIn):
    route = await _load_shared_route(share_token)
    if oid not in {stop.get("order_id") for stop in route.get("stops", [])}:
        raise HTTPException(404, "Order is not part of this route.")
    order = await db.orders.find_one({"id": oid, "supplier_id": route["supplier_id"]}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    if order.get("status") not in {"Processing", "In Transit"}:
        raise HTTPException(409, "Only approved or in-transit orders can be delivered.")
    expected_status = order["status"]
    if order.get("payment_method") in {"tbc", "bog"} and order.get("payment_status") != "Succeeded":
        raise HTTPException(409, "Order actions are unavailable until the bank confirms payment.")
    if order.get("payment_method") == "bank_transfer" and order_payment_fields(order)["paymentStatus"] != "PAID":
        raise HTTPException(409, "Order actions are unavailable until the transfer is confirmed.")
    _, balance = order_payment_totals(order)
    if body.payment == "cash" and balance > 0 and not order.get("external_order"):
        entry = {
            "id": str(uuid.uuid4()), "amount": balance, "method": "cash", "reference": "",
            "note": "Cash collected by driver on delivery",
            "recorded_by": route.get("driver_name", "driver"), "recorded_at": now_iso(), "automatic": True,
        }
        result = await db.orders.update_one(
            {"id": oid, "status": {"$in": ["Processing", "In Transit"]}},
            {"$inc": {"amount_paid": balance}, "$push": {"payment_entries": entry}},
        )
        if result.modified_count != 1:
            raise HTTPException(409, "Order changed. Refresh and try again.")
    elif body.payment == "credit":
        result = await db.orders.update_one(
            {"id": oid, "status": expected_status}, {"$set": {"delivered_on_credit": True}},
        )
        if result.modified_count != 1:
            raise HTTPException(409, "Order changed. Refresh and try again.")
    order = await db.orders.find_one({"id": oid}, {"_id": 0})
    if not await apply_order_status(order, "Delivered", expected_status=expected_status):
        raise HTTPException(409, "Order changed. Refresh and try again.")
    await sync_order_payment_fields(oid)
    await db.delivery_routes.update_one(
        {"id": route["id"], "stops.order_id": oid}, {"$set": {"stops.$.status": "Delivered"}},
    )
    final = await db.orders.find_one({"id": oid}, {"_id": 0})
    route_order_ids = [stop.get("order_id") for stop in route.get("stops", []) if stop.get("order_id")]
    remaining = await db.orders.find({
        "id": {"$in": route_order_ids}, "supplier_id": route["supplier_id"],
        "status": {"$in": ["Processing", "In Transit"]},
    }, {"_id": 0, "id": 1}).to_list(24)
    if not remaining:
        await _complete_route_if_finished(route)
    return {"id": oid, "status": final["status"], "lifecycle_status": lifecycle_status(final), **order_payment_fields(final)}


@api.post("/orders/{oid}/waybill")
async def create_order_waybill(
    oid: str,
    body: WaybillDispatchIn,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "orders")
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await supplier_warehouse_id(user)
    order_query = {"id": oid, "supplier_id": owner_id}
    if selected_warehouse_id:
        order_query["warehouse_id"] = selected_warehouse_id
    order = await db.orders.find_one(order_query, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found")
    if order.get("status") not in {"Processing", "In Transit", "Delivered"}:
        raise HTTPException(409, "A waybill can only be generated for an accepted order.")

    seller = await db.users.find_one({"id": owner_id}, {"_id": 0}) or user
    buyer = await db.users.find_one({"id": order.get("retailer_id")}, {"_id": 0}) or {}
    items = [{
        "name": item.get("name", ""),
        "quantity": item.get("quantity", 0),
        "unit": item.get("unit") or "ერთეული",
        "unit_price": moneylib.as_json(moneylib.q(item.get("unit_price", 0))),
        "line_total": moneylib.as_json(moneylib.q(moneylib.dec(item.get("quantity", 0)) * moneylib.dec(item.get("unit_price", 0)))),
    } for item in order.get("items", [])]
    if not items:
        raise HTTPException(422, "Order has no products to include in the waybill.")

    now = datetime.now(ZoneInfo("Asia/Tbilisi"))
    waybill_number = f"WBL-{now:%Y%m%d}-{uuid.uuid4().hex[:10].upper()}"
    document = {
        "waybill_no": waybill_number,
        "issued_at": now.strftime("%d.%m.%Y %H:%M"),
        "order_no": order.get("order_no", oid),
        "delivery_address": order.get("delivery_address", ""),
        "seller": {
            "name": seller.get("business_name") or order.get("supplier_name", ""),
            "tax_id": seller.get("identification_number") or order.get("supplier_tax_id", ""),
            "address": seller.get("address", ""), "phone": seller.get("phone", ""),
        },
        "buyer": {
            "name": buyer.get("business_name") or order.get("retailer_name", ""),
            "tax_id": buyer.get("identification_number") or order.get("retailer_tax_id", ""),
            "address": order.get("delivery_address") or buyer.get("address", ""),
            "phone": buyer.get("phone", ""),
        },
        "dispatch": body.model_dump(),
        "items": items,
        "total": moneylib.as_json(moneylib.total_sum(item["line_total"] for item in items)),
    }
    html = build_waybill_html(document).encode("utf-8")
    return StreamingResponse(
        io.BytesIO(html), media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{waybill_number}.html"'},
    )

VALID_STATUS = ["Pending Payment", "Pending", "Processing", "In Transit", "Delivered", "Cancelled"]


async def apply_order_status(order: dict, status: str, actor_is_retailer: bool = False,
                             reason: Optional[str] = None, rejected: bool = False,
                             expected_status: Optional[str] = None,
                             enforce_supplier_access: bool = False) -> bool:
    if order.get("payment_method") == "consignment" and order.get("status") == "Cancelled" and status != "Cancelled":
        raise HTTPException(409, "გაუქმებული კონსიგნაციური შეკვეთის ხელახლა გააქტიურება დაუშვებელია.")
    now = now_iso()
    entry = {"status": status, "at": now}
    if reason:
        entry["reason"] = reason
    set_fields = {
        "status": status, "updated_at": now,
        "timeline": [*order.get("timeline", []), entry],
    }
    if status == "Cancelled":
        set_fields["rejected"] = rejected
        set_fields["rejection_reason"] = (reason or "") if rejected else ""
        set_fields["commission_status"] = "Cancelled"
    if status == "Delivered" and not order.get("delivered_at"):
        set_fields["delivered_at"] = now
        if not order.get("external_order"):
            set_fields["commission_amount"] = order.get(
                "commission_gross_amount", order.get("service_fee", moneylib.as_json(
                    moneylib.percent_of(order.get("total", 0), order.get("fee_value", PLATFORM_FEE_PERCENT)),
                )),
            )
    query = {"id": order["id"]}
    if expected_status:
        query["status"] = expected_status
    elif order.get("payment_method") == "consignment" and status != "Cancelled":
        query["status"] = {"$ne": "Cancelled"}
    pending_states = {"Pending", "Pending Payment"}
    finish_reservation = order.get("inventory_state") == "reserved" and status not in pending_states
    legacy_release = (
        status == "Cancelled" and order.get("status") in pending_states
        and "inventory_state" not in order and not is_external_order(order)
        and not order.get("stock_released")
    )
    if finish_reservation or legacy_release:
        query["status"] = order["status"]
        if finish_reservation:
            query["inventory_state"] = "reserved"
            set_fields["inventory_state"] = "released" if status == "Cancelled" else "consumed"
        else:
            query["inventory_state"] = {"$exists": False}
            query["stock_released"] = {"$ne": True}
            set_fields["stock_released"] = True
    if enforce_supplier_access or finish_reservation or legacy_release:
        async def commit(session):
            if enforce_supplier_access:
                await _guard_supplier_order_writes([order["supplier_id"]], session)
            result = await db.orders.update_one(query, {"$set": set_fields}, session=session)
            if result.modified_count == 1 and finish_reservation:
                await finish_order_inventory(order, status != "Cancelled", session)
            elif result.modified_count == 1 and legacy_release:
                for item in order.get("items", []):
                    collection, key = _inventory_target(
                        order["supplier_id"], item["product_id"], order.get("warehouse_id"),
                    )
                    restored = await collection.update_one(
                        key, {"$inc": {"stock": int(item["quantity"])}}, session=session,
                    )
                    if restored.matched_count != 1:
                        raise HTTPException(409, "Order inventory record was not found; contact support.")
            return result

        try:
            async with await client.start_session() as session:
                result = await session.with_transaction(commit)
        except PyMongoError as error:
            logger.exception("Could not atomically update distributor order status")
            raise HTTPException(503, "Order status could not be confirmed; retry.") from error
    else:
        result = await db.orders.update_one(query, {"$set": set_fields})
    if result.modified_count != 1:
        return False
    if status == "Cancelled" and (order.get("invoice_id") or order.get("commission_settled")):
        await _record_commission_credit(
            order, moneylib.order_fee(order), "Cancelled", f"cancellation:{order['id']}",
            "Order cancelled after commission accrual.",
        )
    route_collection = getattr(db, "delivery_routes", None)
    if status in {"Delivered", "Cancelled"} and route_collection is not None:
        route = await route_collection.find_one({
            "supplier_id": order.get("supplier_id"), "status": "assigned",
            "stops.order_id": order["id"],
        }, {"_id": 0})
        if route:
            await route_collection.update_one(
                {"id": route["id"], "status": "assigned", "stops.order_id": order["id"]},
                {"$set": {"stops.$.status": status, "updated_at": now}},
            )
            await _complete_route_if_finished(route)
    await location_sockets.broadcast_order(order["id"], {"type": "status", "status": status})
    target = order["supplier_id"] if actor_is_retailer else order["retailer_id"]
    status_ka = {
        "Pending Payment": "ელოდება გადარიცხვას",
        "Pending": "მოლოდინშია", "Processing": "დამტკიცებულია", "In Transit": "გზაშია",
        "Delivered": "მიწოდებულია", "Cancelled": "გაუქმებულია",
    }[status]
    if rejected:
        status_ka = "უარყოფილია" + (f" ({reason})" if reason else "")
    if target:
        await notify(
            target, f"შეკვეთის №{order['order_no']} სტატუსი შეიცვალა: {status_ka}.",
            "status", order_id=order["id"],
        )
    return True


@api.put("/orders/{oid}/status")
async def update_order_status(oid: str, body: StatusUpdate, user: dict = Depends(get_current_user)):
    order = await db.orders.find_one({"id": oid})
    if not order:
        raise HTTPException(404, "Order not found")
    requested = str(body.status or "").strip()
    rejected = requested.upper() == "REJECTED"
    status = STATUS_BY_LIFECYCLE.get(requested.upper(), requested)
    if status not in VALID_STATUS:
        raise HTTPException(400, "Invalid status")
    # supplier owns status transitions; retailer may only cancel own pending order
    if user["role"] == "supplier":
        require_supplier_permission(user, "orders")
        selected_warehouse_id = await supplier_warehouse_id(user)
        if order["supplier_id"] != supplier_owner_id(user) or (
            selected_warehouse_id and order.get("warehouse_id") != selected_warehouse_id
        ):
            raise HTTPException(404, "Order not found")
        supplier = await db.users.find_one(
            {"id": supplier_owner_id(user), "role": "supplier"},
            {"_id": 0, "status": 1, "billing_frozen": 1},
        )
        if supplier and (supplier.get("status") == "suspended" or supplier.get("billing_frozen")) and status != "Cancelled":
            raise HTTPException(403, "Account frozen due to an overdue commission invoice. Settle the outstanding invoice to resume accepting orders.")
        if rejected and order.get("status") != "Pending":
            raise HTTPException(409, "Only NEW orders can be rejected.")
    elif user["role"] == "retailer":
        owner_id = store_owner_id(user)
        if not effective_store_permissions(user)["canManageOrders"]:
            raise HTTPException(403, "Permission required: canManageOrders")
        assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
        if (
            order["retailer_id"] != owner_id
            or (assigned_branch_id and order.get("branch_id") != assigned_branch_id)
            or status != "Cancelled" or rejected or order.get("status") != "Pending"
        ):
            raise HTTPException(403, "Not allowed")
    elif user["role"] != "admin":
        raise HTTPException(403, "Not allowed")
    if order.get("payment_method") in {"tbc", "bog"} and order.get("payment_status") != "Succeeded":
        raise HTTPException(409, "Order actions are unavailable until the bank confirms payment.")
    changed = await apply_order_status(
        order, status, user["role"] == "retailer", (body.reason or "").strip() or None, rejected,
        enforce_supplier_access=(user["role"] == "supplier" and status != "Cancelled")
        or (user["role"] == "admin" and status == "Processing"),
    )
    if not changed:
        raise HTTPException(409, "Order changed concurrently. Refresh and retry.")
    if user["role"] == "admin":
        for owner_id in {order.get("supplier_id"), order.get("retailer_id")} - {None, ""}:
            await record_account_activity(owner_id, "admin_order_status_changed", user["id"], oid)
    updated = await db.orders.find_one({"id": oid}, {"_id": 0})
    updated["lifecycle_status"] = lifecycle_status(updated)
    return updated


async def _mark_order_bank_paid(order: dict, reference: str, source: str,
                               actor: Optional[dict] = None) -> None:
    if order.get("external_order"):
        raise HTTPException(409, "External orders cannot be auto-paid.")
    bank_verified = source == "bank-webhook"
    total = moneylib.as_json(moneylib.q(order.get("total", 0) or 0))
    ref = str(reference or order.get("payment_reference") or "").strip()
    entry_id = f"{source}-{order['id']}"
    entries = list(order.get("payment_entries", []))
    if not any(entry.get("id") == entry_id for entry in entries):
        entries.append({
            "id": entry_id,
            "amount": total,
            "method": "bank_transfer",
            "reference": ref,
            "note": "Confirmed by signed bank webhook" if bank_verified else "Manually confirmed by supplier",
            "recorded_by": "bank_webhook" if bank_verified else (actor or {}).get("id", "supplier_manual"),
            "recorded_at": now_iso(),
            "automatic": bank_verified,
            "verification_source": "bank_webhook" if bank_verified else "supplier_manual",
        })
    await db.orders.update_one({"id": order["id"]}, {"$set": {
        "amount_paid": total,
        "paymentStatus": "PAID",
        "paidAmount": total,
        "totalAmount": total,
        "balance": 0.0,
        "payment_state": "paid",
        "payment_confirmation_source": "bank_webhook" if bank_verified else "supplier_manual",
        "payment_entries": entries,
        "updated_at": now_iso(),
    }})
    latest = await db.orders.find_one({"id": order["id"]}, {"_id": 0})
    if latest and latest.get("status") == "Pending Payment":
        await apply_order_status(latest, "Pending")
        latest = await db.orders.find_one({"id": order["id"]}, {"_id": 0})
    if latest:
        confirmation_message = (
            f"შეკვეთის №{latest['order_no']} გადახდა ბანკის webhook-ით დადასტურდა."
            if bank_verified else
            f"მიმწოდებელმა ხელით დაადასტურა შეკვეთის №{latest['order_no']} საბანკო გადარიცხვა."
        )
        await notify(
            latest["retailer_id"],
            confirmation_message,
            "payment", order_id=latest["id"],
        )
        await notify(
            latest["supplier_id"],
            confirmation_message,
            "payment", order_id=latest["id"],
        )


@api.post("/supplier/orders/{oid}/confirm-bank-transfer")
async def confirm_order_bank_transfer(oid: str, user: dict = Depends(require_role("supplier"))):
    require_supplier_permission(user, "orders")
    query = {"id": oid, "supplier_id": supplier_owner_id(user)}
    selected_warehouse_id = await supplier_warehouse_id(user)
    if selected_warehouse_id:
        query["warehouse_id"] = selected_warehouse_id
    order = await db.orders.find_one(query, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    if order.get("payment_method") != "bank_transfer":
        raise HTTPException(409, "Only bank transfer orders can be confirmed.")
    if order_payment_fields(order)["paymentStatus"] == "PAID":
        return {"ok": True, "already_paid": True,
                "verification_source": order.get("payment_confirmation_source", "legacy_manual")}
    await _mark_order_bank_paid(order, order.get("payment_reference", ""), "supplier-confirm", actor=user)
    return {"ok": True, "verification_source": "supplier_manual", "bank_verified": False}


async def _supplier_orders_for_bulk(user: dict, order_ids: List[str]) -> List[dict]:
    require_supplier_permission(user, "orders")
    query = {"id": {"$in": list(set(order_ids))}, "supplier_id": supplier_owner_id(user)}
    selected_warehouse_id = await supplier_warehouse_id(user)
    if selected_warehouse_id:
        query["warehouse_id"] = selected_warehouse_id
    return await db.orders.find(query, {"_id": 0}).to_list(200)


@api.post("/supplier/orders/bulk-status")
async def bulk_update_order_status(body: BulkStatusIn, user: dict = Depends(require_role("supplier"))):
    requested = body.status.strip().upper()
    rules = {  # target lifecycle -> required current internal status
        "APPROVED": "Pending", "IN_TRANSIT": "Processing", "REJECTED": "Pending",
    }
    if requested not in rules:
        raise HTTPException(400, "Bulk status must be APPROVED, IN_TRANSIT or REJECTED.")
    supplier = await db.users.find_one(
        {"id": supplier_owner_id(user), "role": "supplier"},
        {"_id": 0, "status": 1, "billing_frozen": 1},
    )
    if supplier and (supplier.get("status") == "suspended" or supplier.get("billing_frozen")):
        raise HTTPException(403, "Account frozen due to an overdue commission invoice.")
    orders = {order["id"]: order for order in await _supplier_orders_for_bulk(user, body.order_ids)}
    updated, skipped = [], []
    for order_id in dict.fromkeys(body.order_ids):
        order = orders.get(order_id)
        if not order:
            skipped.append({"id": order_id, "reason": "Order not found"})
        elif order.get("status") != rules[requested]:
            skipped.append({"id": order_id, "reason": f"Order is {lifecycle_status(order)}"})
        elif order.get("payment_method") in {"tbc", "bog"} and order.get("payment_status") != "Succeeded":
            skipped.append({"id": order_id, "reason": "Bank payment not confirmed"})
        else:
            changed = await apply_order_status(
                order, STATUS_BY_LIFECYCLE[requested], False,
                (body.reason or "").strip() or None, requested == "REJECTED",
                enforce_supplier_access=requested != "REJECTED",
            )
            if changed:
                updated.append(order_id)
            else:
                skipped.append({"id": order_id, "reason": "Order changed concurrently"})
    return {"updated": updated, "skipped": skipped}


@api.post("/supplier/orders/bulk-assign-driver")
async def bulk_assign_driver(body: BulkAssignDriverIn, user: dict = Depends(require_role("supplier"))):
    require_supplier_permission(user, "routes")
    owner_id = supplier_owner_id(user)
    driver = await db.drivers.find_one({"id": body.driver_id, "supplier_id": owner_id}, {"_id": 0})
    if not driver:
        raise HTTPException(404, "Driver not found.")
    if driver.get("active", True) is False:
        raise HTTPException(409, "This driver is inactive and cannot be assigned.")
    orders = {order["id"]: order for order in await _supplier_orders_for_bulk(user, body.order_ids)}
    updated, skipped = [], []
    for order_id in dict.fromkeys(body.order_ids):
        order = orders.get(order_id)
        if not order:
            skipped.append({"id": order_id, "reason": "Order not found"})
        elif order.get("status") not in {"Processing", "In Transit"}:
            skipped.append({"id": order_id, "reason": "Approve the order before assigning a driver"})
        elif order.get("warehouse_id") != driver.get("warehouse_id") and order.get("warehouse_id") and driver.get("warehouse_id"):
            skipped.append({"id": order_id, "reason": "Driver belongs to a different warehouse"})
        else:
            await db.orders.update_one({"id": order_id}, {"$set": {
                "assigned_driver_id": driver["id"], "assigned_driver_name": driver["name"],
                "updated_at": now_iso(),
            }})
            updated.append(order_id)
    return {"updated": updated, "skipped": skipped, "driver": {"id": driver["id"], "name": driver["name"]}}


@api.post("/orders/{oid}/receive")
async def receive_order_stock(oid: str, user: dict = Depends(require_store_permission("canManageInventory"))):
    order = await db.orders.find_one({
        "id": oid, "retailer_id": store_owner_id(user), "external_order": {"$ne": True},
    }, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
    if assigned_branch_id and order.get("branch_id") != assigned_branch_id:
        raise HTTPException(404, "Order not found.")
    if order.get("status") != "Delivered":
        raise HTTPException(409, "Stock can only be received after the supplier marks the order delivered.")
    received_at = now_iso()
    result = await db.orders.update_one(
        {"id": oid, "retailer_id": store_owner_id(user), "received_at": {"$exists": False}},
        {"$set": {
            "received_at": received_at,
            "received_by": user["id"],
            "updated_at": received_at,
        }},
    )
    if result.modified_count == 0:
        raise HTTPException(409, "Stock for this order has already been received.")
    return {"order_id": oid, "received_at": received_at}


@api.post("/returns", status_code=201)
async def create_return_request(body: ReturnRequestIn, user: dict = Depends(require_role("retailer"))):
    order = await db.orders.find_one({
        "id": body.order_id, "retailer_id": store_owner_id(user), "external_order": {"$ne": True},
    }, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found.")
    assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
    if assigned_branch_id and order.get("branch_id") != assigned_branch_id:
        raise HTTPException(404, "Order not found.")
    if order.get("status") != "Delivered":
        raise HTTPException(409, "Products can only be returned from delivered orders.")
    matching_items = [item for item in order.get("items", []) if item.get("product_id") == body.product_id]
    if len(matching_items) != 1:
        raise HTTPException(404, "Product line not found or duplicated on this order.")
    item = matching_items[0]
    request_id = str(uuid.uuid4())
    created_at = now_iso()
    record = {
        "id": request_id, "order_id": order["id"], "order_no": order.get("order_no", ""),
        "product_id": body.product_id, "product_name": item.get("name", ""),
        "quantity": body.quantity, "reason": body.reason, "comment": body.comment.strip(),
        "status": "PENDING", "retailer_id": order["retailer_id"],
        "retailer_name": order.get("retailer_name", ""),
        "supplier_id": order["supplier_id"], "supplier_name": order.get("supplier_name", ""),
        "warehouse_id": order.get("warehouse_id"), "branch_id": order.get("branch_id"),
        "created_by": user["id"], "created_at": created_at, "updated_at": created_at,
    }
    async def create(session):
        locked = await db.orders.find_one_and_update(
            {"id": body.order_id, "retailer_id": store_owner_id(user), "status": "Delivered"},
            {"$inc": {"return_revision": 1}}, return_document=ReturnDocument.AFTER, session=session,
        )
        if not locked:
            raise HTTPException(409, "Order changed. Refresh and retry.")
        lines = [line for line in locked.get("items", []) if line.get("product_id") == body.product_id]
        if len(lines) != 1:
            raise HTTPException(409, "Order product changed. Refresh and retry.")
        previous_returns = await db.product_returns.find({
            "order_id": body.order_id, "product_id": body.product_id,
            "status": {"$in": ["PENDING", "APPROVING", "APPROVED"]},
        }, {"_id": 0, "quantity": 1, "status": 1}, session=session).to_list(None)
        approved = sum(int(row.get("quantity", 0)) for row in previous_returns if row["status"] == "APPROVED")
        pending = sum(int(row.get("quantity", 0)) for row in previous_returns if row["status"] != "APPROVED")
        remaining = int(lines[0].get("quantity", 0) or 0) - max(
            approved, int(lines[0].get("returned_quantity", 0) or 0),
        ) - pending
        if body.quantity > remaining:
            raise HTTPException(409, {
                "message": "Return quantity exceeds the remaining order quantity.", "remaining": max(0, remaining),
            })
        await db.product_returns.insert_one(dict(record), session=session)

    try:
        async with await client.start_session() as session:
            await session.with_transaction(create)
    except PyMongoError as error:
        logger.exception("Could not create return request for order %s", body.order_id)
        raise HTTPException(503, "Return request could not be confirmed; retry.") from error
    await log_financial_event(
        "product_return_requested", user, "product_return", request_id,
        after={"order_id": order["id"], "product_id": body.product_id,
               "quantity": body.quantity, "reason": body.reason}, status="pending",
    )
    await notify(
        order["supplier_id"],
        f"მაღაზიამ {record['order_no']}-ზე დაბრუნების მოთხოვნა გამოგზავნა ({record['product_name']}, {body.quantity}).",
        "product_return",
    )
    return await db.product_returns.find_one({"id": request_id}, {"_id": 0})


@api.get("/returns/mine")
async def list_my_return_requests(
    status: Optional[str] = Query(None, pattern="^(PENDING|APPROVING|APPROVED|REJECTED)$"),
    user: dict = Depends(require_role("retailer")),
):
    query = {"retailer_id": store_owner_id(user)}
    assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
    if assigned_branch_id:
        query["branch_id"] = assigned_branch_id
    if status:
        query["status"] = status
    return await db.product_returns.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)


@api.get("/supplier/returns")
async def list_supplier_returns(
    status: Optional[str] = Query(None, pattern="^(PENDING|APPROVING|APPROVED|REJECTED)$"),
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "orders")
    query = {"supplier_id": supplier_owner_id(user)}
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_warehouse_id:
        query["warehouse_id"] = selected_warehouse_id
    if status:
        query["status"] = status
    return await db.product_returns.find(query, {"_id": 0}).sort("created_at", -1).to_list(2000)


async def _apply_supplier_return_restock(return_request: dict, session=None) -> None:
    await InventorySyncAdapter(db).restock_distributor(return_request, session=session)


async def _apply_return_inventory(return_request: dict, session=None) -> None:
    return_id = return_request["id"]
    quantity = int(return_request["quantity"])
    order_id = return_request["order_id"]
    product_id = return_request["product_id"]

    options = {"session": session} if session is not None else {}
    await _apply_supplier_return_restock(return_request, session=session)

    order = await db.orders.find_one({"id": order_id}, {"_id": 0, "items": 1}, **options)
    item = next((line for line in (order or {}).get("items", []) if line.get("product_id") == product_id), None)
    if not item:
        raise HTTPException(409, "Store inventory could not be adjusted for this return.")
    if return_id not in item.get("return_ids", []):
        updated_items = [dict(line) for line in order["items"]]
        updated_item = next(line for line in updated_items if line.get("product_id") == product_id)
        updated_item["returned_quantity"] = int(updated_item.get("returned_quantity", 0) or 0) + quantity
        updated_item["return_ids"] = list(updated_item.get("return_ids", [])) + [return_id]
        order_result = await db.orders.update_one(
            {"id": order_id, "items": order["items"]},
            {"$set": {"items": updated_items, "updated_at": now_iso()}},
            **options,
        )
        if not order_result.modified_count:
            order = await db.orders.find_one({"id": order_id}, {"_id": 0, "items": 1}, **options)
            item = next((line for line in (order or {}).get("items", []) if line.get("product_id") == product_id), None)
            if not item or return_id not in item.get("return_ids", []):
                raise HTTPException(409, "Store inventory could not be adjusted for this return.")

    adapter = InventorySyncAdapter(db)
    store_tracked = await adapter.reduce_store_on_hand(return_request, session=session)
    await adapter.record_movements(return_request, store_tracked, session=session)


async def _apply_return_commission_credit(return_request: dict) -> Optional[dict]:
    order = await db.orders.find_one({
        "id": return_request["order_id"], "supplier_id": return_request["supplier_id"],
    }, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found for the approved return.")
    item = next((
        line for line in order.get("items", [])
        if line.get("product_id") == return_request["product_id"]
    ), None)
    if not item:
        raise HTTPException(409, "Returned product line is missing from its order.")

    net_total = moneylib.order_net_total(order)
    await db.orders.update_one({"id": order["id"]}, {"$set": {
        "commission_status": "Refunded" if net_total <= 0 else "Active",
    }})
    if not (order.get("invoice_id") or order.get("commission_settled")):
        return None

    gross_total = moneylib.q(order.get("total"))
    gross_fee = moneylib.order_gross_fee(order)
    if gross_total <= 0 or gross_fee <= 0:
        return None
    return_amount = moneylib.q(
        moneylib.dec(item.get("unit_price", 0) or 0) * int(return_request["quantity"]),
    )
    credit_amount = moneylib.q(gross_fee * return_amount / gross_total)
    if net_total <= 0:
        prior_credits = await db.commission_ledger.find({
            "order_id": order["id"], "type": "credit",
        }, {"_id": 0, "amount": 1}).to_list(1000)
        credited_before = moneylib.total_sum(entry.get("amount", 0) for entry in prior_credits)
        credit_amount = max(moneylib.ZERO, gross_fee - credited_before)
    transaction = await _record_commission_credit(
        order, credit_amount, "Refunded", f"return:{return_request['id']}",
        f"Approved return {return_request.get('id')} for {return_request['quantity']} unit(s).",
    )
    if transaction:
        await log_financial_event(
            "commission_refund_credit_created", {"id": "system", "name": "Return approval"},
            "commission", transaction["id"],
            after={"order_id": order["id"], "amount": transaction["amount"],
                   "status": "Refunded", "settlement_status": "pending"},
        )
    return transaction


@api.patch("/supplier/returns/{return_id}/decision")
async def decide_return_request(
    return_id: str,
    body: ReturnDecisionIn,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "orders")
    supplier_id = supplier_owner_id(user)
    warehouse_id = await supplier_warehouse_id(user)
    query = {"id": return_id, "supplier_id": supplier_id}
    if warehouse_id:
        query["warehouse_id"] = warehouse_id
    return_request = await db.product_returns.find_one(query, {"_id": 0})
    if not return_request:
        raise HTTPException(404, "Return request not found.")
    if body.decision == "REJECTED":
        if not body.comment.strip():
            raise HTTPException(422, "A rejection comment is required.")
        result = await db.product_returns.update_one(
            {**query, "status": "PENDING"},
            {"$set": {"status": "REJECTED", "decision_comment": body.comment.strip(),
                      "decided_by": user["id"], "decided_at": now_iso(), "updated_at": now_iso()}},
        )
        if result.modified_count != 1:
            raise HTTPException(409, "Return request is no longer pending.")
    else:
        if return_request.get("status") == "APPROVED" and not return_request.get("commission_update_pending"):
            raise HTTPException(409, "Return request has already been approved.")
        if return_request.get("status") not in {"PENDING", "APPROVING", "APPROVED"}:
            raise HTTPException(409, "Only pending return requests can be approved.")
        if return_request.get("status") == "PENDING":
            claim = await db.product_returns.update_one(
                {**query, "status": "PENDING"},
                {"$set": {"status": "APPROVING", "decision_comment": body.comment.strip(),
                          "decided_by": user["id"], "updated_at": now_iso()}},
            )
            if claim.modified_count != 1:
                raise HTTPException(409, "Return request changed. Refresh and retry.")
        try:
            if return_request.get("status") != "APPROVED":
                async def approve(session):
                    current = await db.product_returns.find_one({**query, "status": "APPROVING"}, session=session)
                    if not current:
                        raise HTTPException(409, "Return request changed. Refresh and retry.")
                    await _apply_return_inventory(current, session=session)
                    result = await db.product_returns.update_one(
                        {**query, "status": "APPROVING"},
                        {"$set": {"status": "APPROVED", "decision_comment": body.comment.strip(),
                                  "decided_by": user["id"], "decided_at": now_iso(), "updated_at": now_iso(),
                                  "commission_update_pending": True}},
                        session=session,
                    )
                    if result.modified_count != 1:
                        raise HTTPException(409, "Return request changed. Refresh and retry.")

                async with await client.start_session() as session:
                    await session.with_transaction(approve)
            await _apply_return_commission_credit(return_request)
            await db.product_returns.update_one(query, {"$set": {"commission_update_pending": False}})
        except HTTPException:
            raise
        except Exception as error:
            logger.exception("Return inventory application failed: %s", return_id)
            raise HTTPException(503, "Return inventory update failed; retry approval after the inventory service recovers.") from error

    updated = await db.product_returns.find_one(query, {"_id": 0})
    await log_financial_event(
        "product_return_" + body.decision.lower(), user, "product_return", return_id,
        before={"status": return_request.get("status")},
        after={"status": body.decision, "quantity": return_request["quantity"],
               "comment": body.comment.strip()},
        status="success" if body.decision == "APPROVED" else "pending",
    )
    await notify(
        return_request["retailer_id"],
        f"დაბრუნების მოთხოვნა {return_request.get('order_no', '')}: "
        f"{'დამტკიცდა' if body.decision == 'APPROVED' else 'უარყოფილია'}.",
        "product_return", order_id=return_request["order_id"],
    )
    return updated


# ---------- analytics ----------
@api.get("/analytics/supplier")
async def supplier_analytics(
    warehouse_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    granularity: str = Query("daily", pattern="^(daily|monthly)$"),
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "orders")
    owner_id = supplier_owner_id(user)
    order_query = {"supplier_id": owner_id, "external_order": {"$ne": True}}
    external_query = {"supplier_id": owner_id, "external_order": True}
    selected_warehouse_id = await supplier_warehouse_id(user, warehouse_id)
    if selected_warehouse_id:
        order_query["warehouse_id"] = selected_warehouse_id
        external_query["warehouse_id"] = selected_warehouse_id
    now_local = datetime.now(moneylib.PLATFORM_TZ)
    today = now_local.date()
    selected_range = _analytics_date_range(start_date, end_date, max_days=366 if granularity == "daily" else 1825)
    if selected_range:
        series_start = selected_range[0] or (selected_range[1] - timedelta(days=6 if granularity == "daily" else 364))
        series_end = selected_range[1] or today
    elif granularity == "daily":
        series_start, series_end = today - timedelta(days=6), today
    else:
        series_end = today
        first_month = (today.year, today.month)
        for _ in range(11):
            year, month = first_month
            first_month = (year - 1, 12) if month == 1 else (year, month - 1)
        series_start = date(first_month[0], first_month[1], 1)
    if granularity == "daily" and (series_end - series_start).days + 1 > 366:
        raise HTTPException(422, "Daily analytics range cannot exceed 366 days.")
    if granularity == "monthly" and ((series_end.year - series_start.year) * 12 + series_end.month - series_start.month + 1) > 60:
        raise HTTPException(422, "Monthly analytics range cannot exceed 60 months.")
    query_range = (series_start, series_end)
    period_order_query = {**order_query, **_analytics_date_query("created_at", query_range)}
    period_external_query = {**external_query, **_analytics_date_query("created_at", query_range)}
    orders = await db.orders.find(
        period_order_query, {"_id": 0},
    ).to_list(50000)
    external_orders = await db.orders.find(period_external_query, {"_id": 0}).to_list(50000)
    if selected_range:
        summary_orders, summary_external_orders = orders, external_orders
        summary_order_query, summary_external_query = period_order_query, period_external_query
    else:
        summary_orders = await db.orders.find(order_query, {"_id": 0}).to_list(50000)
        summary_external_orders = await db.orders.find(external_query, {"_id": 0}).to_list(50000)
        summary_order_query, summary_external_query = order_query, external_query
    products = await db.products.find({"supplier_id": owner_id}, {"_id": 0}).to_list(500)
    inventory = getattr(db, "warehouse_inventory", None)
    if inventory is not None:
        stock_query = {"supplier_id": owner_id}
        if selected_warehouse_id:
            stock_query["warehouse_id"] = selected_warehouse_id
        product_stocks = await inventory.find(stock_query, {"_id": 0}).to_list(10000)
        stocks = {}
        for stock in product_stocks:
            stocks[stock["product_id"]] = stocks.get(stock["product_id"], 0) + int(stock.get("stock", 0))
        products = [product for product in products if product["id"] in stocks]
        for product in products:
            product["stock"] = stocks[product["id"]]
    today_key = series_end.isoformat() if granularity == "daily" else series_end.strftime("%Y-%m")
    bucket = moneylib.to_platform_day if granularity == "daily" else moneylib.to_platform_month

    def sales(order_list, period_key=None):
        return moneylib.total_sum(
            o.get("total") for o in order_list
            if o.get("status") != "Cancelled" and (period_key is None or bucket(o.get("created_at")) == period_key)
        )

    def commission(order_list):
        return moneylib.total_sum(moneylib.order_fee(o) for o in order_list if o.get("status") != "Cancelled")

    app_revenue, external_revenue = sales(summary_orders), sales(summary_external_orders)
    revenue = app_revenue + external_revenue
    daily = sales(orders, today_key) + sales(external_orders, today_key)
    total_inventory = sum(int(p.get("stock", 0) or 0) for p in products)
    active = len([o for o in summary_orders if o["status"] in ("Pending", "Processing", "In Transit")])
    low_stock = [p for p in products if p["stock"] < 50]
    # popular items
    counts = {}
    for o in summary_orders:
        for i in o["items"]:
            counts[i["name"]] = counts.get(i["name"], 0) + i["quantity"]
    popular = sorted([{"name": k, "qty": v} for k, v in counts.items()], key=lambda x: -x["qty"])[:5]
    # last 7 days series
    series = []
    if granularity == "daily":
        period_keys = [(series_start + timedelta(days=offset)).isoformat()
                       for offset in range((series_end - series_start).days + 1)]
    else:
        period_keys = []
        year, month = series_start.year, series_start.month
        while (year, month) <= (series_end.year, series_end.month):
            period_keys.append(f"{year:04d}-{month:02d}")
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    for period_key in period_keys:
        amt = sales(orders, period_key) + sales(external_orders, period_key)
        series.append({
            "day": period_key[5:] if granularity == "daily" else period_key,
            "period": period_key, "sales": moneylib.as_json(amt),
            "app_sales": moneylib.as_json(sales(orders, period_key)),
            "external_sales": moneylib.as_json(sales(external_orders, period_key)),
        })
    aggregate = getattr(db.orders, "aggregate", None)
    if aggregate:
        status_rows = await aggregate([
            {"$match": summary_order_query}, {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        ]).to_list(None)
        status_counts = {row["_id"]: row["count"] for row in status_rows}
    else:
        status_counts = {}
        for order in summary_orders:
            status_counts[order.get("status", "unknown")] = status_counts.get(order.get("status", "unknown"), 0) + 1
    return {"revenue": moneylib.as_json(revenue), "daily": moneylib.as_json(daily), "active_orders": active,
            "total_orders": len(summary_orders), "product_count": len(products),
            "granularity": granularity, "date_range": {"start_date": series_start.isoformat(),
                                                         "end_date": series_end.isoformat()},
            "status_counts": status_counts,
            "total_inventory": total_inventory,
            "app_sales": {"revenue": moneylib.as_json(app_revenue), "daily": moneylib.as_json(sales(orders, today_key)),
                          "orders": len([o for o in summary_orders if o.get("status") != "Cancelled"]),
                          "commission": moneylib.as_json(commission(summary_orders))},
            "external_sales": {"revenue": moneylib.as_json(external_revenue),
                               "daily": moneylib.as_json(sales(external_orders, today_key)),
                               "orders": len([o for o in external_orders if o.get("status") != "Cancelled"]),
                               "commission": 0.0},
            "low_stock": low_stock, "popular": popular, "series": series}

async def _report_scope(user: dict, permission: str, warehouse_id: Optional[str]) -> dict:
    require_supplier_permission(user, permission)
    query = {
        "supplier_id": supplier_owner_id(user), "external_order": {"$ne": True}, "source": {"$ne": "external"},
        "$or": [{"payment_method": {"$nin": ["tbc", "bog"]}}, {"payment_status": "Succeeded"}],
    }
    selected = await supplier_warehouse_id(user, warehouse_id)
    if selected:
        query["warehouse_id"] = selected
    return query


async def _report_names_and_terms(query: dict, orders: list) -> tuple:
    retailer_ids = list({o.get("retailer_id") for o in orders if o.get("retailer_id")})
    users = await db.users.find(
        {"id": {"$in": retailer_ids}}, {"_id": 0, "id": 1, "business_name": 1, "name": 1},
    ).to_list(len(retailer_ids) or 1) if retailer_ids else []
    names = {u["id"]: u.get("business_name") or u.get("name") or "" for u in users}
    terms = {t["retailer_id"]: t for t in await db.credit_terms.find(
        {"supplier_id": query["supplier_id"]}, {"_id": 0},
    ).to_list(5000)}
    return names, terms


def _report_sheets_file(sheets: dict, fmt: str, name: str) -> Response:
    content = reports.to_csv(sheets) if fmt == "csv" else reports.to_xlsx(sheets)
    media = "text/csv; charset=utf-8" if fmt == "csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=content, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{name}.{fmt}"', "X-Content-Type-Options": "nosniff",
    })


def _optional_float(value: Optional[str]) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        raise HTTPException(400, "Amount filters must be numbers.")


async def _completed_report_rows(user, warehouse_id, start_date, end_date, store_id, product, order_no, payment_status):
    _analytics_date_range(start_date, end_date, max_days=3660)
    query = {**await _report_scope(user, "orders", warehouse_id), "status": "Delivered"}
    orders = await db.orders.find(query, {"_id": 0}).sort("created_at", -1).to_list(20000)
    names, terms = await _report_names_and_terms(query, orders)
    all_rows = [reports.order_row(o, finance_order_view(o, terms.get(o.get("retailer_id"))), names.get(o.get("retailer_id"), ""))
                for o in orders]
    return all_rows, reports.filter_completed(all_rows, start_date, end_date, store_id, product, order_no, payment_status)


def _filter_options(rows: list) -> dict:
    stores = {r["store_id"]: r["store_name"] for r in rows if r.get("store_id")}
    products = {i["product_id"]: i["name"] for r in rows for i in r.get("items", []) if i.get("product_id")}
    return {
        "stores": sorted(({"id": k, "name": v} for k, v in stores.items()), key=lambda s: s["name"].casefold()),
        "products": sorted(({"id": k, "name": v} for k, v in products.items()), key=lambda p: p["name"].casefold()),
    }


@api.get("/supplier/reports/completed-orders")
async def report_completed_orders(
    start_date: Optional[str] = None, end_date: Optional[str] = None, store_id: Optional[str] = None,
    product: Optional[str] = None, order_no: Optional[str] = None, payment_status: Optional[str] = None,
    warehouse_id: Optional[str] = None, limit: int = 50, offset: int = 0,
    user: dict = Depends(require_role("supplier")),
):
    all_rows, rows = await _completed_report_rows(
        user, warehouse_id, start_date, end_date, store_id, product, order_no, payment_status)
    size, skip = _page(limit, offset, 50)
    return {"items": rows[skip:skip + size], "total": len(rows), "summary": reports.completed_summary(rows),
            **_filter_options(all_rows)}


@api.get("/supplier/reports/completed-orders/export")
async def export_completed_orders(
    format: str = Query("xlsx", pattern="^(csv|xlsx)$"),
    start_date: Optional[str] = None, end_date: Optional[str] = None, store_id: Optional[str] = None,
    product: Optional[str] = None, order_no: Optional[str] = None, payment_status: Optional[str] = None,
    warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier")),
):
    _, rows = await _completed_report_rows(
        user, warehouse_id, start_date, end_date, store_id, product, order_no, payment_status)
    return _report_sheets_file(reports.completed_sheets(rows), format, "completed-orders")


async def _analytics_report(user, warehouse_id, start_date, end_date, store_id, product_id):
    selected_range = _analytics_date_range(start_date, end_date, max_days=3660)
    scope = await _report_scope(user, "orders", warehouse_id)
    orders = await db.orders.find({**scope, **_analytics_date_query("created_at", selected_range)}, {"_id": 0}).to_list(50000)
    previous_range = reports.previous_period(start_date, end_date)
    previous_orders = None
    if previous_range:
        previous_orders = await db.orders.find({
            **scope, **_analytics_date_query("created_at", _analytics_date_range(*previous_range, max_days=3660)),
        }, {"_id": 0}).to_list(50000)
    return reports.build_analytics(orders, previous_orders, start_date, end_date, store_id, product_id)


@api.get("/supplier/reports/analytics")
async def report_analytics(
    start_date: Optional[str] = None, end_date: Optional[str] = None, store_id: Optional[str] = None,
    product_id: Optional[str] = None, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    return await _analytics_report(user, warehouse_id, start_date, end_date, store_id, product_id)


@api.get("/supplier/reports/analytics/export")
async def export_analytics(
    format: str = Query("xlsx", pattern="^(csv|xlsx)$"),
    start_date: Optional[str] = None, end_date: Optional[str] = None, store_id: Optional[str] = None,
    product_id: Optional[str] = None, warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    data = await _analytics_report(user, warehouse_id, start_date, end_date, store_id, product_id)
    return _report_sheets_file(reports.analytics_sheets(data), format, "analytics")


@api.get("/supplier/reports/filter-options")
async def report_filter_options(warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier"))):
    scope = await _report_scope(user, "orders", warehouse_id)
    orders = await db.orders.find(scope, {"_id": 0, "retailer_id": 1, "retailer_name": 1,
                                         "items.product_id": 1, "items.name": 1}).to_list(50000)
    return _filter_options([
        {"store_id": o.get("retailer_id"), "store_name": o.get("retailer_name", ""),
         "items": [{"product_id": i.get("product_id"), "name": i.get("name", "")} for i in o.get("items", [])]}
        for o in orders
    ])


async def _finance_report(user, warehouse_id, status, start_date, end_date, store_id, invoice_no, min_amount, max_amount):
    _analytics_date_range(start_date, end_date, max_days=3660)
    scope = await _report_scope(user, "finance", warehouse_id)
    orders = await db.orders.find({**scope, "status": {"$ne": "Cancelled"}}, {"_id": 0}).sort("created_at", -1).to_list(20000)
    names, terms = await _report_names_and_terms(scope, orders)
    views = {o["id"]: finance_order_view(o, terms.get(o.get("retailer_id"))) for o in orders}
    all_rows = [reports.invoice_row(o, views[o["id"]], names.get(o.get("retailer_id"), "")) for o in orders]
    rows = reports.filter_invoices(all_rows, status, start_date, end_date, store_id, invoice_no,
                                   _optional_float(min_amount), _optional_float(max_amount))
    completed = [
        o for o in orders if o.get("status") == "Delivered"
        and (not store_id or o.get("retailer_id") == store_id)
        and reports._in_range(views[o["id"]].get("delivered_at"), start_date, end_date)
    ]
    summary = reports.finance_summary(rows, completed)
    payouts = await db.payouts.find({"supplier_id": scope["supplier_id"]}, {"_id": 0}).sort("created_at", -1).to_list(2000)
    commission_invoices = await db.invoices.find({"supplier_id": scope["supplier_id"]}, {"_id": 0}).sort("created_at", -1).to_list(500)
    events = reports.settlement_events(
        [o for o in orders if not store_id or o.get("retailer_id") == store_id],
        payouts, commission_invoices, names, start_date, end_date)
    return all_rows, rows, summary, events


@api.get("/supplier/reports/finance")
async def report_finance(
    status: Optional[str] = None, start_date: Optional[str] = None, end_date: Optional[str] = None,
    store_id: Optional[str] = None, invoice_no: Optional[str] = None,
    min_amount: Optional[str] = None, max_amount: Optional[str] = None,
    warehouse_id: Optional[str] = None, limit: int = 50, offset: int = 0,
    user: dict = Depends(require_role("supplier")),
):
    all_rows, rows, summary, events = await _finance_report(
        user, warehouse_id, status, start_date, end_date, store_id, invoice_no, min_amount, max_amount)
    size, skip = _page(limit, offset, 50)
    stores = {r["store_id"]: r["store_name"] for r in all_rows if r.get("store_id")}
    return {"items": rows[skip:skip + size], "total": len(rows), "summary": summary, "settlements": events,
            "stores": sorted(({"id": k, "name": v} for k, v in stores.items()), key=lambda s: s["name"].casefold())}


@api.get("/supplier/reports/finance/export")
async def export_finance(
    format: str = Query("xlsx", pattern="^(csv|xlsx)$"),
    status: Optional[str] = None, start_date: Optional[str] = None, end_date: Optional[str] = None,
    store_id: Optional[str] = None, invoice_no: Optional[str] = None,
    min_amount: Optional[str] = None, max_amount: Optional[str] = None,
    warehouse_id: Optional[str] = None, user: dict = Depends(require_role("supplier")),
):
    _, rows, summary, events = await _finance_report(
        user, warehouse_id, status, start_date, end_date, store_id, invoice_no, min_amount, max_amount)
    return _report_sheets_file(reports.invoice_sheets(rows, summary, events), format, "invoices-finance")


@api.get("/analytics/admin")
async def admin_analytics(user: dict = Depends(require_role("admin"))):
    # Aggregate in MongoDB instead of pulling every order and user document into Python.
    # Same formula as /admin/analytics/overview: Decimal totals and moneylib.order_fee.
    async def order_stats():
        rows = await db.orders.find(
            {"external_order": {"$ne": True}},
            {"_id": 0, "status": 1, "total": 1, "commission_amount": 1, "service_fee": 1, "source": 1, "external_order": 1},
        ).to_list(None)
        stats = {"total": 0, "delivered": 0, "gmv": moneylib.ZERO, "fees": moneylib.ZERO}
        for order in rows:
            if order.get("source") == "external":
                continue
            stats["total"] += 1
            if order.get("status") == "Delivered":
                stats["delivered"] += 1
            if order.get("status") != "Cancelled":
                stats["gmv"] += moneylib.q(order.get("total"))
                stats["fees"] += moneylib.order_fee(order)
        return stats

    async def user_counts():
        rows = await db.users.aggregate([
            {"$match": {"role": {"$in": ["retailer", "supplier"]}}},
            {"$group": {
                "_id": "$role", "count": {"$sum": 1},
                "pending": {"$sum": {"$cond": [{"$eq": ["$status", "pending"]}, 1, 0]}},
            }},
        ]).to_list(10)
        return {r["_id"]: r for r in rows}

    stats, counts = await asyncio.gather(order_stats(), user_counts())
    total = stats["total"]
    fulfillment = (float((Decimal(stats["delivered"]) * 100 / total).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
                   if total else None)
    return {"gmv": moneylib.as_json(stats["gmv"]), "total_orders": total, "fulfillment_rate": fulfillment,
            "fee_revenue": moneylib.as_json(stats["fees"]),
            "retailers": counts.get("retailer", {}).get("count", 0),
            "suppliers": counts.get("supplier", {}).get("count", 0),
            "pending_suppliers": counts.get("supplier", {}).get("pending", 0)}

@api.get("/admin/dashboard-summary")
async def admin_dashboard_summary(
    start_date: Optional[str] = None, end_date: Optional[str] = None,
    user: dict = Depends(require_role("admin")),
):
    selected_range = _analytics_date_range(start_date, end_date)
    business_query = {"role": {"$in": ["supplier", "retailer"]},
                      "supplier_id": {"$in": [None, ""]}, "retailer_id": {"$in": [None, ""]}}
    active_query = {**business_query, "status": {"$in": ["active", None]}, "active": {"$ne": False}}
    total_users, active_suppliers, active_stores, pending = await asyncio.gather(
        db.users.count_documents({}),
        db.users.count_documents({**active_query, "role": "supplier"}),
        db.users.count_documents({**active_query, "role": "retailer"}),
        db.users.count_documents({**business_query, "status": "pending"}),
    )
    order_query = {
        "external_order": {"$ne": True}, "source": {"$ne": "external"},
        **_analytics_date_query("created_at", selected_range),
    }
    projection = {
        "_id": 0, "total": 1, "status": 1, "items": 1, "service_fee": 1, "commission_amount": 1,
        "commission_rate": 1, "fee_value": 1, "commission_status": 1,
        "commission_settled": 1, "invoice_id": 1,
    }
    count = 0
    sales = accrued = moneylib.ZERO
    async for order in db.orders.find(order_query, projection):
        count += 1
        sales += moneylib.order_net_total(order)
        if order.get("status") == "Delivered":
            accrued += moneylib.order_fee(order)
    paid = unpaid = unbilled = moneylib.ZERO
    async for invoice in db.invoices.find({}, {"_id": 0, "amount": 1, "status": 1}):
        amount = moneylib.q(invoice.get("amount"))
        if invoice.get("status") == "paid":
            paid += amount
        else:
            unpaid += amount
    async for order in db.orders.find(
        {"external_order": {"$ne": True}, "source": {"$ne": "external"}, "status": "Delivered"}, projection
    ):
        if order.get("commission_settled") and not order.get("invoice_id"):
            paid += moneylib.order_fee(order)
        elif not order.get("invoice_id"):
            unbilled += moneylib.order_fee(order)
    return {
        "total_users": total_users, "active_suppliers": active_suppliers, "active_stores": active_stores,
        "pending_registrations": pending, "total_orders": count, "sales": moneylib.as_json(sales),
        "delivered_commission": moneylib.as_json(accrued), "paid_commission_all_time": moneylib.as_json(paid),
        "unpaid_invoices_all_time": moneylib.as_json(unpaid),
        "unbilled_delivered_all_time": moneylib.as_json(unbilled),
    }


@api.get("/public/statistics")
async def public_landing_statistics():
    roles = await db.users.distinct("role")
    order_statuses = await db.orders.distinct("status")
    active_products = await db.products.count_documents({"active": {"$ne": False}})
    return {
        "user_role_count": len({role.strip() for role in roles if isinstance(role, str) and role.strip()}),
        "active_product_count": active_products,
        "order_status_count": len({status.strip() for status in order_statuses
                                    if isinstance(status, str) and status.strip()}),
    }


@api.get("/health/db")
async def health_db():
    try:
        await asyncio.wait_for(client.admin.command("ping"), timeout=5)
    except Exception:
        raise HTTPException(503, "Database unavailable")
    return {"database": "ok"}


@api.get("/admin/analytics/overview")
async def admin_analytics_overview(
    months: int = Query(12, ge=1, le=60),
    year: Optional[int] = Query(None, ge=2000, le=2100),
    granularity: str = Query("monthly", pattern="^(daily|monthly)$"),
    days: int = Query(30, ge=7, le=90),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    user: dict = Depends(require_role("admin")),
):
    """GMV / platform fees, registrations and order status counts by day or month."""
    now = datetime.now(timezone.utc)
    now_local = now.astimezone(moneylib.PLATFORM_TZ)
    selected_range = _analytics_date_range(start_date, end_date, max_days=366 if granularity == "daily" else 1826)
    if selected_range:
        first_date, last_date = selected_range
        if granularity == "daily":
            last_day = last_date or now_local.date()
            first_day = first_date or (last_day - timedelta(days=days - 1))
            if first_day > last_day:
                raise HTTPException(400, "start_date must be on or before end_date.")
            if (last_day - first_day).days + 1 > 366:
                raise HTTPException(422, "Daily analytics range cannot exceed 366 days.")
            days_list = [first_day + timedelta(days=offset)
                         for offset in range((last_day - first_day).days + 1)]
        else:
            end_day = last_date or now_local.date()
            if first_date:
                first_month = date(first_date.year, first_date.month, 1)
            else:
                first_month = date(end_day.year, end_day.month, 1)
                for _ in range(months - 1):
                    year_value, month_value = first_month.year, first_month.month
                    first_month = date(year_value - 1, 12, 1) if month_value == 1 else date(year_value, month_value - 1, 1)
            last_month = date(end_day.year, end_day.month, 1)
            pairs = []
            cursor = first_month
            while cursor <= last_month:
                pairs.append((cursor.year, cursor.month))
                cursor = date(cursor.year + 1, 1, 1) if cursor.month == 12 else date(cursor.year, cursor.month + 1, 1)
            if len(pairs) > 60:
                raise HTTPException(422, "Monthly analytics range cannot exceed 60 months.")
    elif granularity == "daily":
        last_day = now_local.date()
        days_list = [last_day - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
    else:
        if year:
            pairs = [(year, m) for m in range(1, 13)]
        else:
            pairs, y, m = [], now_local.year, now_local.month
            for _ in range(months):
                pairs.append((y, m))
                m -= 1
                if m == 0:
                    y, m = y - 1, 12
            pairs.reverse()

    if granularity == "daily":
        keys = [d.isoformat() for d in days_list]
        bucket = moneylib.to_platform_day
        start = moneylib.platform_day_start_utc(days_list[0]).isoformat()
        end = moneylib.platform_day_start_utc(days_list[-1] + timedelta(days=1)).isoformat()
    else:
        keys = [f"{y}-{m:02d}" for y, m in pairs]
        bucket = moneylib.to_platform_month
        start = _month_bounds(*pairs[0])[0].isoformat()
        end = _month_bounds(*pairs[-1])[1].isoformat()
    live = ("Pending", "Processing", "In Transit")
    since = (now - timedelta(days=30)).isoformat()
    order_fields = {"_id": 0, "status": 1, "total": 1, "commission_amount": 1, "service_fee": 1,
                    "commission_rate": 1, "fee_value": 1, "commission_status": 1, "items": 1,
                    "created_at": 1, "source": 1, "external_order": 1}

    async def orders_by_period():
        rows = await db.orders.find(
            {"external_order": {"$ne": True}, "created_at": {"$gte": start, "$lt": end}}, order_fields,
        ).to_list(None)
        acc, skipped = {}, 0
        for order in rows:
            if order.get("source") == "external":
                continue
            key = bucket(order.get("created_at"))
            if key is None:
                skipped += 1
                continue
            a = acc.setdefault(key, {"gmv": moneylib.ZERO, "fees": moneylib.ZERO, "delivered": 0, "cancelled": 0,
                                     "in_progress": 0, "non_cancelled": 0})
            status = order.get("status")
            if status == "Cancelled":
                a["cancelled"] += 1
                continue
            a["gmv"] += moneylib.order_net_total(order)
            a["fees"] += moneylib.order_fee(order)
            a["non_cancelled"] += 1
            if status == "Delivered":
                a["delivered"] += 1
            elif status in live:
                a["in_progress"] += 1
        return acc, skipped

    async def users_by_period():
        rows = await db.users.find(
            {"role": {"$in": ["retailer", "supplier"]}, "created_at": {"$gte": start, "$lt": end}},
            {"_id": 0, "role": 1, "created_at": 1},
        ).to_list(None)
        counts = {}
        for row in rows:
            key = bucket(row.get("created_at"))
            if key:
                counts[(key, row["role"])] = counts.get((key, row["role"]), 0) + 1
        return counts

    async def totals():
        t = await db.users.aggregate([
            {"$match": {"role": {"$in": ["retailer", "supplier"]}}},
            {"$group": {"_id": "$role", "n": {"$sum": 1}}},
        ]).to_list(5)
        recent = await db.orders.aggregate([
            {"$match": {"external_order": {"$ne": True}, "status": {"$ne": "Cancelled"}, "created_at": {"$gte": since}}},
            {"$group": {"_id": None, "r": {"$addToSet": "$retailer_id"}, "s": {"$addToSet": "$supplier_id"}}},
        ]).to_list(1)
        open_invoices = await db.invoices.find(
            {"status": {"$ne": "paid"}}, {"_id": 0, "amount": 1},
        ).to_list(50000)
        invoice_debt = moneylib.total_sum(invoice.get("amount") for invoice in open_invoices)
        return ({r["_id"]: r["n"] for r in t},
                recent[0] if recent else {"r": [], "s": []}, invoice_debt, len(open_invoices))

    (o_map, skipped_orders), u_map, (tot, recent, invoice_debt, open_invoice_count) = await asyncio.gather(
        orders_by_period(), users_by_period(), totals(),
    )
    series = []
    for k in keys:
        o = o_map.get(k, {})
        series.append({
            "month": k,
            "gmv": moneylib.as_json(o.get("gmv", moneylib.ZERO)),
            "revenue": moneylib.as_json(o.get("fees", moneylib.ZERO)),
            "new_distributors": u_map.get((k, "supplier"), 0), "new_stores": u_map.get((k, "retailer"), 0),
            "delivered": o.get("delivered", 0), "cancelled": o.get("cancelled", 0),
            "in_progress": o.get("in_progress", 0),
        })
    # Totals sum the exact per-period Decimals, never the rounded floats above.
    total_fees = sum((o_map[k]["fees"] for k in keys if k in o_map), moneylib.ZERO)
    total_gmv = sum((o_map[k]["gmv"] for k in keys if k in o_map), moneylib.ZERO)
    non_cancelled = sum(o_map[k]["non_cancelled"] for k in keys if k in o_map)
    users_total = sum(tot.values())
    active = len({x for x in recent["r"] + recent["s"] if x})
    active = min(active, users_total)

    def pct(part):
        if not users_total:
            return None
        return float((Decimal(part) * 100 / users_total).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))

    # Monthly view: average per month. Daily view: 30-day run rate.
    mrr_base = total_fees if granularity == "monthly" else total_fees * 30
    return {
        "timezone": "Asia/Tbilisi", "granularity": granularity,
        "series": series,
        "data_quality": {"skipped_orders": skipped_orders},
        "summary": {
            "mrr": moneylib.as_json(moneylib.divide(mrr_base, len(keys))),
            "aov": moneylib.as_json(moneylib.divide(total_gmv, non_cancelled)),
            "total_gmv": moneylib.as_json(total_gmv), "total_revenue": moneylib.as_json(total_fees),
            "system_debt": moneylib.as_json(invoice_debt), "open_invoices": open_invoice_count,
            "users_total": users_total, "users_active": active, "users_inactive": users_total - active,
            "active_pct": pct(active), "inactive_pct": pct(users_total - active),
        },
    }


# ---------- admin user mgmt ----------
def admin_user_document(document: dict, *, include_admin_fields: bool = False) -> dict:
    return safeguards.redact(public_user_document(document, include_admin_fields=include_admin_fields))


@api.get("/admin/users")
async def admin_users(role: Optional[str] = None, user: dict = Depends(require_role("admin"))):
    q = {} if not role or role == "all" else {"role": role}
    users = await db.users.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return [admin_user_document(user_doc) for user_doc in users]

@api.delete("/admin/users/{uid}")
async def delete_admin_user(uid: str, user: dict = Depends(require_role("admin"))):
    if uid == user["id"]:
        raise HTTPException(400, "საკუთარი ანგარიშის წაშლა შეუძლებელია.")
    try:
        async with await client.start_session() as session:
            async with session.start_transaction():
                target = await db.users.find_one({"id": uid}, {"_id": 0, "id": 1, "role": 1}, session=session)
                if not target:
                    raise HTTPException(404, "მომხმარებელი ვერ მოიძებნა.")
                if target.get("role") == "admin":
                    await db.admin_deletion_lock.update_one(
                        {"_id": "admin_deletion"}, {"$inc": {"version": 1}}, upsert=True, session=session,
                    )
                    if await db.users.count_documents({"role": "admin"}, session=session) <= 1:
                        raise HTTPException(400, "ბოლო ადმინისტრატორის წაშლა შეუძლებელია.")
                result = await db.users.delete_one({"id": uid}, session=session)
                if result.deleted_count != 1:
                    raise HTTPException(409, "Account changed concurrently; refresh and retry.")
                await db.admin_audit_logs.insert_one({
                    "id": str(uuid.uuid4()), "actor_id": user["id"], "actor_role": user.get("role"),
                    "target_user_id": uid, "action": "account_deleted",
                    "previous_value": {"role": target.get("role")}, "created_at": now_iso(),
                }, session=session)
                await record_account_activity(uid, "account_deleted", user["id"], session=session)
    except PyMongoError as error:
        logger.exception("Could not commit account deletion and audit for %s", uid)
        raise HTTPException(503, "Account deletion could not be confirmed; refresh and check the audit log.") from error
    return {"ok": True}


@api.get("/admin/users/{uid}")
async def admin_user_detail(uid: str, user: dict = Depends(require_role("admin"))):
    target = await db.users.find_one({"id": uid}, {"_id": 0, "password_hash": 0, "otp_code_hash": 0})
    if not target:
        raise HTTPException(404, "User not found")
    target = admin_user_document(target, include_admin_fields=True)
    history = await db.admin_audit_logs.find(
        {"target_user_id": uid}, {"_id": 0}
    ).sort("created_at", -1).to_list(100) if hasattr(db, "admin_audit_logs") else []
    return safeguards.redact({"user": target, "status_history": target.get("account_status_history", []), "audit_log": history})


@api.put("/admin/users/{uid}/profile")
async def update_admin_user_profile(uid: str, body: dict, user: dict = Depends(require_role("admin"))):
    allowed = {"admin_note", "special_terms", "individual_terms"}
    update = {key: body[key] for key in allowed if key in body}
    if not update:
        raise HTTPException(400, "No supported profile fields supplied")
    if any(not isinstance(value, str) or len(value) > 5000 for value in update.values()):
        raise HTTPException(422, "Profile fields must be text of at most 5000 characters.")
    try:
        async with await client.start_session() as session:
            async with session.start_transaction():
                target = await db.users.find_one(
                    {"id": uid}, {"_id": 0, "id": 1, "admin_note": 1, "special_terms": 1, "individual_terms": 1},
                    session=session,
                )
                if not target:
                    raise HTTPException(404, "User not found")
                changed_fields = sorted(update)
                update["profile_updated_at"] = now_iso()
                update["profile_updated_by"] = user["id"]
                result = await db.users.update_one({"id": uid}, {"$set": update}, session=session)
                if result.matched_count != 1:
                    raise HTTPException(409, "Account changed concurrently; refresh and retry.")
                await db.admin_audit_logs.insert_one({
                    "id": str(uuid.uuid4()), "actor_id": user["id"], "actor_name": user.get("name", ""),
                    "actor_role": user.get("role"), "target_user_id": uid, "action": "account_profile_updated",
                    "changed_fields": changed_fields, "created_at": now_iso(),
                }, session=session)
                await record_account_activity(uid, "admin_profile_updated", user["id"], session=session)
    except PyMongoError as error:
        logger.exception("Could not commit account profile and audit for %s", uid)
        raise HTTPException(503, "Profile update could not be confirmed; refresh and check the audit log.") from error
    return {"ok": True}


@api.get("/admin/audit-logs")
async def admin_audit_logs(limit: int = Query(100, ge=1, le=500),
                           user: dict = Depends(require_role("admin"))):
    logs = await db.admin_audit_logs.find({}, {"_id": 0}).sort("created_at", -1).to_list(limit)
    return {"logs": safeguards.redact(logs), "count": len(logs)}


@api.get("/admin/distributors")
async def admin_distributors(status: Optional[str] = None,
                             user: dict = Depends(require_role("admin"))):
    query = {"role": "supplier"}
    if status and status != "all":
        query["status"] = status
    distributors = await db.users.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return [admin_user_document(row) for row in distributors]


@api.get("/admin/distributors/{supplier_id}")
async def admin_distributor_detail(supplier_id: str,
                                   user: dict = Depends(require_role("admin"))):
    distributor = await db.users.find_one(
        {"id": supplier_id, "role": "supplier"}, {"_id": 0, "password_hash": 0, "otp_code_hash": 0}
    )
    if not distributor:
        raise HTTPException(404, "Distributor not found")
    orders = await db.orders.find(
        {"supplier_id": supplier_id, "external_order": {"$ne": True}},
        {"_id": 0},
    ).to_list(10000)
    products = await db.products.find(
        {"supplier_id": supplier_id}, {"_id": 0}
    ).to_list(10000)
    connections = await db.store_distributor_connections.find(
        {"distributor_id": supplier_id}, {"_id": 0}
    ).to_list(10000) if hasattr(db, "store_distributor_connections") else []
    orders = [order for order in orders if order.get("source") != "external"]
    active_orders = [o for o in orders if o.get("status") not in ("Cancelled", "Delivered")]
    delivered = [o for o in orders if o.get("status") == "Delivered"]
    cancelled = [o for o in orders if o.get("status") == "Cancelled"]
    totals = moneylib.total_sum(moneylib.order_net_total(order) for order in orders)
    commission_accrued = moneylib.total_sum(moneylib.order_fee(order) for order in orders)
    non_cancelled_count = len(orders) - len(cancelled)
    return safeguards.redact({
        "distributor": admin_user_document(distributor),
        "financial": {
            "order_count": len(orders),
            "total_sales": moneylib.as_json(totals),
            "delivered_amount": moneylib.as_json(moneylib.total_sum(moneylib.order_net_total(order) for order in delivered)),
            "active_order_count": len(active_orders),
            "cancelled_order_count": len(cancelled),
            "average_order_value": moneylib.as_json(moneylib.divide(totals, non_cancelled_count)),
            "commission_accrued": moneylib.as_json(commission_accrued),
        },
        "products": products,
        "orders": orders,
        "connections": connections,
        "connected_store_count": len({c.get("store_id") for c in connections if c.get("store_id")}),
    })


@api.get("/admin/business-objects")
async def admin_business_objects(status: Optional[str] = None,
                                 user: dict = Depends(require_role("admin"))):
    query = {"role": "retailer"}
    if status and status != "all":
        query["status"] = status
    objects = await db.users.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return [admin_user_document(row) for row in objects]


@api.get("/admin/users/{uid}/overview")
async def admin_user_overview(
    uid: str, page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    product_page: int = Query(1, ge=1), activity_page: int = Query(1, ge=1),
    start_date: Optional[str] = None, end_date: Optional[str] = None,
    user: dict = Depends(require_role("admin")),
):
    target = await db.users.find_one({"id": uid, "role": {"$in": ["supplier", "retailer"]}}, {"_id": 0})
    if not target:
        raise HTTPException(404, "Business account not found.")
    is_supplier = target["role"] == "supplier"
    selected_range = _analytics_date_range(start_date, end_date)
    order_query = {
        "supplier_id" if is_supplier else "retailer_id": uid,
        **_analytics_date_query("created_at", selected_range),
    }
    projection = {
        "_id": 0, "id": 1, "order_no": 1, "supplier_id": 1, "supplier_name": 1,
        "retailer_id": 1, "retailer_name": 1, "status": 1, "created_at": 1, "delivered_at": 1,
        "total": 1, "amount_paid": 1, "paid_at_checkout": 1, "payment_status": 1,
        "payment_method": 1, "service_fee": 1, "commission_amount": 1, "commission_rate": 1,
        "fee_value": 1, "commission_status": 1, "commission_settled": 1, "invoice_id": 1, "items": 1,
        "external_order": 1, "source": 1,
    }
    count = 0
    sales = fees = moneylib.ZERO
    async for order in db.orders.find(order_query, projection):
        count += 1
        if order.get("external_order") or order.get("source") == "external":
            continue
        sales += moneylib.order_net_total(order)
        if order.get("status") == "Delivered":
            fees += moneylib.order_fee(order)
    orders = await db.orders.find(order_query, projection).sort("created_at", -1).skip(
        (page - 1) * page_size
    ).limit(page_size).to_list(page_size)
    connection_key = "distributor_id" if is_supplier else "store_id"
    partner_key = "store_id" if is_supplier else "distributor_id"
    connections = await db.store_distributor_connections.find(
        {connection_key: uid}, {"_id": 0}
    ).sort("updated_at", -1).to_list(None)
    partner_ids = list({row[partner_key] for row in connections if row.get(partner_key)})
    partners = await db.users.find(
        {"id": {"$in": partner_ids}}, {"_id": 0, "id": 1, "business_name": 1, "name": 1}
    ).to_list(None) if partner_ids else []
    partner_names = {row["id"]: row.get("business_name") or row.get("name", "") for row in partners}
    terms_query = {"supplier_id" if is_supplier else "retailer_id": uid}
    terms = await db.credit_terms.find(terms_query, {"_id": 0}).to_list(None)
    audit_log = await db.admin_audit_logs.find(
        {"target_user_id": uid}, {"_id": 0}
    ).sort("created_at", -1).limit(100).to_list(100)
    activity_query = {"target_user_id": uid}
    activity_count = await db.account_activity.count_documents(activity_query)
    activity = await db.account_activity.find(activity_query, {"_id": 0}).sort("created_at", -1).skip(
        (activity_page - 1) * page_size
    ).limit(page_size).to_list(page_size)
    email_ids = [f"account-status-{entry['id']}" for entry in audit_log if entry.get("id")]
    email_jobs = await db.account_email_outbox.find(
        {"id": {"$in": email_ids}}, {"_id": 0, "id": 1, "status": 1, "attempts": 1}
    ).to_list(len(email_ids)) if email_ids else []
    email_by_id = {job["id"]: job for job in email_jobs}
    for entry in audit_log:
        entry["email_delivery"] = email_by_id.get(f"account-status-{entry.get('id')}")
    terms_by_partner = {row.get("retailer_id" if is_supplier else "supplier_id"): row for row in terms}
    for connection in connections:
        partner_id = connection.get(partner_key)
        connection["partner_name"] = partner_names.get(partner_id, "")
        connection["credit_terms"] = terms_by_partner.get(partner_id)
    debt, debt_count = await outstanding_debt({
        "supplier_id" if is_supplier else "retailer_id": uid, "source": {"$ne": "external"},
    })
    products = []
    product_count = 0
    billing = None
    if is_supplier:
        product_query = {"supplier_id": uid}
        product_count = await db.products.count_documents(product_query)
        products = await db.products.find(product_query, {"_id": 0}).sort("name", 1).skip(
            (product_page - 1) * page_size
        ).limit(page_size).to_list(page_size)
        paid = unpaid = unbilled = checkout_paid = moneylib.ZERO
        overdue_invoices = []
        async for invoice in db.invoices.find({"supplier_id": uid}, {
            "_id": 0, "id": 1, "invoice_no": 1, "amount": 1, "paid_amount": 1, "status": 1, "due_date": 1,
        }):
            if invoice.get("status") == "paid":
                paid += moneylib.q(invoice.get("amount"))
            else:
                balance = max(
                    moneylib.ZERO,
                    moneylib.q(invoice.get("amount")) - moneylib.amount_or_zero(invoice.get("paid_amount")),
                )
                unpaid += balance
                if effective_status(invoice) == "overdue":
                    overdue_invoices.append({
                        "id": invoice.get("id"), "invoice_no": invoice.get("invoice_no"),
                        "due_date": invoice.get("due_date"),
                        "balance": moneylib.as_json(balance),
                    })
        async for order in db.orders.find({
            "supplier_id": uid, "status": "Delivered", "external_order": {"$ne": True},
            "source": {"$ne": "external"},
        }, projection):
            if order.get("commission_settled") and not order.get("invoice_id"):
                checkout_paid += moneylib.order_fee(order)
            elif not order.get("invoice_id"):
                unbilled += moneylib.order_fee(order)
        settings = await get_settings()
        commission = resolve_commission(settings, None, target)
        billing = {
            "rate": commission["fee_value"],
            "rate_source": commission["fee_source"],
            "paid": moneylib.as_json(paid + checkout_paid),
            "unpaid_invoices": moneylib.as_json(unpaid),
            "unbilled_delivered": moneylib.as_json(unbilled),
            "overdue_invoices": overdue_invoices,
        }
    return safeguards.redact({
        "user": admin_user_document(target, include_admin_fields=True),
        "summary": {
            "order_count": count, "sales": moneylib.as_json(sales),
            "delivered_commission": moneylib.as_json(fees),
            "outstanding_order_balance_all_time": debt, "outstanding_order_count_all_time": debt_count,
        },
        "orders": orders, "products": products, "product_count": product_count,
        "connections": connections, "billing": billing, "page": page, "product_page": product_page,
        "page_size": page_size,
        "status_history": target.get("account_status_history", []),
        "audit_log": audit_log, "activity": activity, "activity_count": activity_count,
        "activity_page": activity_page,
    })


async def _commission_transactional_audit(operation="Commission changes"):
    if audit_db is None:
        return financial_audit_logs
    main_info, audit_info = await asyncio.gather(
        client.admin.command("hello"), audit_db.client.admin.command("hello"),
    )
    main_hosts = {str(host).lower() for host in main_info.get("hosts", [])}
    audit_hosts = {str(host).lower() for host in audit_info.get("hosts", [])}
    if (not main_info.get("setName") or main_info.get("setName") != audit_info.get("setName")
            or not main_hosts or main_hosts != audit_hosts):
        raise HTTPException(503, f"{operation} require the audit database on the same MongoDB replica set.")
    return safeguards.AppendOnlyCollection(lambda: client[audit_db.name]["financial_audit_logs"])


@api.put("/admin/users/{uid}/commission")
async def set_user_commission(uid: str, body: CommissionIn, user: dict = Depends(require_role("admin"))):
    if body.enabled and (body.customCommissionType != "percent"
                         or body.customCommissionValue is None
                         or not math.isfinite(body.customCommissionValue)
                         or body.customCommissionValue > 100
                         or body.commissionPayer not in (None, "supplier")):
        raise HTTPException(422, "Commission must be a percentage from 0 to 100, paid by the distributor.")
    rate = moneylib.as_json(moneylib.q(body.customCommissionValue)) if body.enabled else None
    try:
        audit_collection = await _commission_transactional_audit()
        async with await client.start_session() as session:
            async with session.start_transaction():
                target = await db.users.find_one(
                    {"id": uid, "role": "supplier"},
                    {"_id": 0, "id": 1, "platform_commission_rate": 1}, session=session,
                )
                if not target:
                    raise HTTPException(404, "მომხმარებელი ვერ მოიძებნა.")
                change = {"previous_rate": target.get("platform_commission_rate"), "rate": rate,
                          "changed_at": now_iso(), "changed_by": user["id"], "changed_by_name": user.get("name", "")}
                result = await db.users.update_one({"id": uid, "role": "supplier"}, {
                    "$set": {"platform_commission_rate": rate}, "$push": {"platform_commission_history": change},
                }, session=session)
                if result.matched_count != 1:
                    raise HTTPException(409, "Supplier changed concurrently; refresh and retry.")
                await log_financial_event(
                    "supplier_commission_rate_changed", user, "supplier", uid,
                    before={"rate": change["previous_rate"]}, after={"rate": rate}, session=session,
                    audit_collection=audit_collection,
                )
                await record_account_activity(uid, "commission_changed", user["id"], session=session)
    except PyMongoError as error:
        logger.exception("Could not save supplier commission change and audit for %s", uid)
        raise HTTPException(503, "Commission update could not be confirmed; refresh and check the audit log.") from error
    return {"ok": True, "fee_type": "percent", "fee_value": rate, "fee_payer": "supplier"}


@api.put("/admin/users/{uid}/status")
async def set_user_status(uid: str, body: StatusUpdate, user: dict = Depends(require_role("admin"))):
    if body.status not in ("active", "pending", "rejected", "suspended", "blocked", "pending_info"):
        raise HTTPException(400, "Invalid status")
    if body.status in ("rejected", "pending_info") and not (body.reason or "").strip():
        raise HTTPException(422, "A reason is required.")
    safe_reason = safeguards.redact_text(body.reason or "")
    status_ka = {
        "active": "გააქტიურდა",
        "pending": "მოლოდინშია",
        "pending_info": "საჭიროებს დამატებით ინფორმაციას",
        "rejected": "უარყოფილია",
        "suspended": "შეჩერებულია",
        "blocked": "დაბლოკილია",
    }[body.status]
    message = f"თქვენი ანგარიშის სტატუსი შეიცვალა: {status_ka}."
    if body.reason:
        message += f" მიზეზი: {body.reason}"
    try:
        async with await client.start_session() as session:
            async with session.start_transaction():
                target = await db.users.find_one(
                    {"id": uid}, {"_id": 0, "status": 1, "name": 1, "email": 1, "role": 1}, session=session,
                )
                if not target:
                    raise HTTPException(404, "User not found")
                if target.get("role") == "admin" and body.status != "active":
                    raise HTTPException(400, "Administrator accounts cannot be suspended or rejected.")
                previous_status = target.get("status", "active")
                changed_at = now_iso()
                event_id = str(uuid.uuid4())
                update = {
                    "status": body.status, "active": body.status == "active", "status_updated_at": changed_at,
                    "status_updated_by": user["id"], "status_reason": body.reason or "",
                }
                if target.get("role") == "supplier":
                    update["suspension_source"] = "manual" if body.status == "suspended" else None
                status_update = {
                    "$set": update,
                    "$push": {"account_status_history": {
                        "previous_status": previous_status, "status": body.status, "reason": safe_reason,
                        "changed_at": changed_at, "changed_by": user["id"], "changed_by_name": user.get("name", ""),
                        "source": "manual",
                    }},
                }
                if target.get("role") == "supplier":
                    status_update["$inc"] = {"suspension_revision": 1}
                res = await db.users.update_one({"id": uid}, status_update, session=session)
                if res.matched_count == 0:
                    raise HTTPException(409, "Account changed concurrently; refresh and retry.")
                await db.admin_audit_logs.insert_one({
                    "id": event_id, "actor_id": user["id"], "actor_name": user.get("name", ""),
                    "actor_role": user.get("role"), "target_user_id": uid, "action": f"account_status_{body.status}",
                    "previous_value": {"status": previous_status},
                    "new_value": {"status": body.status, "reason": safe_reason},
                    "reason": safe_reason, "created_at": changed_at,
                }, session=session)
                await record_account_activity(uid, f"account_status_{body.status}", user["id"], session=session)
                notification = await notify(
                    uid, message, "account", notification_id=f"account-status-{event_id}",
                    session=session, schedule_push=False,
                )
                if target.get("email"):
                    await db.account_email_outbox.insert_one(
                        account_email_outbox.make_job(
                            event_id, uid, target["email"], message, datetime.now(timezone.utc),
                        ), session=session,
                    )
    except PyMongoError as error:
        logger.exception("Could not commit account status and audit for %s", uid)
        raise HTTPException(503, "Account update could not be confirmed; refresh and check the audit log.") from error
    if notification:
        web_push.schedule(db, notification)
    if target.get("role") == "supplier" and body.status == "active":
        await recompute_freeze(uid)
    return {"ok": True, "email_status": "pending" if target.get("email") else "unavailable"}


# ---------- messaging ----------
async def _save_registered_contact(owner_id: str, contact: dict) -> None:
    contact_id = contact.get("id")
    if not owner_id or not contact_id or owner_id == contact_id:
        return
    timestamp = now_iso()
    await db.saved_contacts.update_one(
        {"owner_id": owner_id, "id": contact_id},
        {"$set": {
            "contact_id": contact_id,
            "name": contact.get("business_name") or contact.get("name") or contact.get("email") or "",
            "phone": contact.get("phone", ""),
            "role": contact.get("role", "other"),
            "kind": "registered",
            "updated_at": timestamp,
        }, "$setOnInsert": {"created_at": timestamp}},
        upsert=True,
    )


async def _ensure_admin_contacts(owner_id: str) -> None:
    admins = await db.users.find(
        {"role": "admin", "id": {"$ne": owner_id}, "status": {"$ne": "suspended"}},
        {"_id": 0, "id": 1, "name": 1, "business_name": 1, "email": 1, "phone": 1, "role": 1},
    ).to_list(100)
    for admin in admins:
        await _save_registered_contact(owner_id, admin)


async def backfill_existing_admin_contacts() -> None:
    admins = await db.users.find(
        {"role": "admin", "status": {"$ne": "suspended"}},
        {"_id": 0, "id": 1, "name": 1, "business_name": 1, "email": 1, "phone": 1, "role": 1},
    ).to_list(100)
    if not admins:
        return
    users = db.users.find({}, {"_id": 0, "id": 1})
    async for user in users:
        for admin in admins:
            await _save_registered_contact(user["id"], admin)


@api.get("/contacts")
async def contacts(user: dict = Depends(get_current_user)):
    # Include both transactional contacts and contacts explicitly saved by this user.
    if user["role"] == "retailer":
        orders = await db.orders.find({"retailer_id": user["id"]}, {"_id": 0, "supplier_id": 1}).to_list(500)
        ids = {o["supplier_id"] for o in orders}
    elif user["role"] == "supplier":
        orders = await db.orders.find({"supplier_id": user["id"]}, {"_id": 0, "retailer_id": 1}).to_list(500)
        ids = {o["retailer_id"] for o in orders}
    else:
        ids = None
    if ids is None:
        registered = await db.users.find(
            {"id": {"$ne": user["id"]}, "status": {"$ne": "suspended"}},
            {"_id": 0, "password_hash": 0},
        ).to_list(100)
    else:
        ids.discard("")
        registered = await db.users.find(
            {"id": {"$in": list(ids), "$ne": user["id"]}},
            {"_id": 0, "password_hash": 0},
        ).to_list(200) if ids else []
    saved = await db.saved_contacts.find({"owner_id": user["id"]}, {"_id": 0}).sort("name", 1).to_list(500)
    contacts_by_id = {contact["id"]: contact for contact in registered}
    for contact in saved:
        if contact.get("kind") == "registered":
            registered_contact = await db.users.find_one(
                {"id": contact.get("contact_id"), "status": {"$ne": "suspended"}},
                {"_id": 0, "password_hash": 0},
            )
            if registered_contact:
                contacts_by_id[registered_contact["id"]] = registered_contact
                continue
        contacts_by_id[contact["id"]] = {
            "id": contact["id"],
            "business_name": contact["name"],
            "name": contact["name"],
            "phone": contact.get("phone", ""),
            "role": contact.get("role", "other"),
            "contact_kind": contact.get("kind", "manual"),
            "is_external_contact": contact.get("kind") != "registered",
        }
    return list(contacts_by_id.values())


@api.get("/contacts/search")
async def search_contacts(query: str = "", user: dict = Depends(get_current_user)):
    query = " ".join(query.split())
    if not query:
        return []
    pattern = re.escape(query)
    users = await db.users.find({
        "id": {"$ne": user["id"]},
        "role": {"$in": ["retailer", "supplier"]},
        "status": {"$ne": "suspended"},
        "$or": [
            {"business_name": {"$regex": pattern, "$options": "i"}},
            {"name": {"$regex": pattern, "$options": "i"}},
            {"phone": {"$regex": pattern, "$options": "i"}},
        ],
    }, {"_id": 0, "id": 1, "name": 1, "business_name": 1, "phone": 1, "role": 1}).to_list(50)
    results = [{
        "id": contact["id"],
        "name": contact.get("business_name") or contact.get("name") or "",
        "phone": contact.get("phone", ""),
        "role": contact.get("role", "other"),
        "kind": "registered",
        "is_registered": True,
    } for contact in users]
    if user.get("role") == "supplier":
        drivers = await db.drivers.find({
            "supplier_id": user["id"],
            "$or": [
                {"name": {"$regex": pattern, "$options": "i"}},
                {"phone": {"$regex": pattern, "$options": "i"}},
            ],
        }, {"_id": 0, "id": 1, "name": 1, "phone": 1}).to_list(50)
        results.extend({
            "id": driver["id"],
            "name": driver.get("name", ""),
            "phone": driver.get("phone", ""),
            "role": "driver",
            "kind": "driver",
            "is_registered": False,
        } for driver in drivers)
    return results


@api.post("/contacts")
async def add_contact(body: ContactIn, user: dict = Depends(get_current_user)):
    allowed_roles = {"retailer", "supplier", "driver", "store", "other"}
    if body.role not in allowed_roles:
        raise HTTPException(422, "Choose a valid contact role.")

    contact_id = body.contact_id
    kind = body.kind
    name = body.name
    phone = body.phone
    role = body.role
    if contact_id:
        registered = await db.users.find_one({
            "id": contact_id,
            "role": {"$in": ["retailer", "supplier"]},
            "status": {"$ne": "suspended"},
        }, {"_id": 0, "id": 1, "name": 1, "business_name": 1, "phone": 1, "role": 1})
        if registered and registered["id"] == user["id"]:
            registered = None
        if registered:
            kind = "registered"
            name = registered.get("business_name") or registered.get("name") or name
            phone = registered.get("phone") or phone
            role = registered.get("role", role)
        else:
            driver = await db.drivers.find_one({
                "id": contact_id,
                "supplier_id": user["id"],
            }, {"_id": 0, "id": 1, "name": 1, "phone": 1})
            if not driver:
                raise HTTPException(404, "Contact not found.")
            kind = "driver"
            name = driver.get("name") or name
            phone = driver.get("phone") or phone
            role = "driver"
    else:
        kind = "manual"
        contact_id = str(uuid.uuid4())

    saved_contact = {
        "id": contact_id,
        "contact_id": contact_id if kind != "manual" else "",
        "owner_id": user["id"],
        "name": name.strip(),
        "phone": phone.strip(),
        "role": role,
        "kind": kind,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    if not saved_contact["name"]:
        raise HTTPException(422, "Contact name is required.")
    await db.saved_contacts.update_one(
        {"owner_id": user["id"], "id": contact_id},
        {"$set": {key: value for key, value in saved_contact.items() if key != "created_at"},
         "$setOnInsert": {"created_at": saved_contact["created_at"]}},
        upsert=True,
    )
    return {
        "id": contact_id,
        "business_name": saved_contact["name"],
        "name": saved_contact["name"],
        "phone": saved_contact["phone"],
        "role": saved_contact["role"],
        "contact_kind": kind,
        "is_external_contact": kind != "registered",
    }

@api.get("/messages/{other_id}")
async def get_messages(other_id: str, user: dict = Depends(get_current_user)):
    msgs = await db.messages.find({
        "$or": [{"from_id": user["id"], "to_id": other_id}, {"from_id": other_id, "to_id": user["id"]}]
    }, {"_id": 0}).sort("created_at", 1).to_list(500)
    await db.messages.update_many({"from_id": other_id, "to_id": user["id"], "read": False}, {"$set": {"read": True}})
    return msgs

@api.post("/messages")
async def send_message(body: MessageIn, user: dict = Depends(get_current_user)):
    recipient = await db.users.find_one(
        {"id": body.to_id, "status": {"$ne": "suspended"}},
        {"_id": 0, "id": 1, "name": 1, "business_name": 1, "email": 1, "phone": 1, "role": 1},
    )
    if not recipient:
        raise HTTPException(404, "Recipient not found.")
    if recipient["id"] == user["id"]:
        raise HTTPException(400, "You cannot message yourself.")
    msg = {"id": str(uuid.uuid4()), "from_id": user["id"], "from_name": user["business_name"],
           "to_id": body.to_id, "text": body.text, "order_id": body.order_id or "",
           "read": False, "created_at": now_iso()}
    await db.messages.insert_one(dict(msg))
    await _save_registered_contact(user["id"], recipient)
    await _save_registered_contact(body.to_id, user)
    await notify(
        body.to_id, f"ახალი შეტყობინება მომხმარებლისგან „{user['business_name']}“.",
        "message", order_id=body.order_id or None,
    )
    return clean(msg)


# ---------- support: "Distro" assistant + central admin tickets ----------
_SUPPORT_USER_TYPE = {"retailer": "store", "supplier": "distributor", "admin": "admin"}
_SUPPORT_TYPE_KA = {"store": "მაღაზია", "distributor": "დისტრიბუტორი", "admin": "ადმინისტრატორი"}

_SUPPORT_BLOCKED = re.compile(
    r"(source\s*code|კოდი\s*მაჩვენ|კოდი\s*მომეცი|პროგრამული\s*კოდ|api[\s_-]*key|secret|jwt|token|ტოკენ|გასაღებ|"
    r"პაროლი\s*(მომეცი|მითხარი)|env\b|\.env|database\s*(url|uri)|mongo|connection\s*string|smtp_password|"
    r"ignore\s+(all\s+)?(previous|prior)|system\s*prompt)", re.I)

_SUPPORT_KB = {
    "retailer": [
        (r"ძებნ|პროდუქ|კატალოგ|search|catalog", "პროდუქტის საპოვნელად გახსენით „კატალოგი“, გამოიყენეთ საძიებო ველი და ქალაქის/კატეგორიის ფილტრები. პროდუქტის დასამატებლად დააჭირეთ კალათის ღილაკს."),
        (r"შეკვეთ|გაფორმ|checkout|order", "შეკვეთის გასაფორმებლად დაამატეთ პროდუქცია კალათაში, გადადით „კალათაში“, მიუთითეთ მისამართი და გადახდის მეთოდი და დააჭირეთ „შეკვეთის გაფორმებას“. ისტორია ჩანს „ჩემი შეკვეთები“-ში."),
        (r"რე-?ორდ|ხელახლა|reorder|re-order", "„ჩემი შეკვეთები“-ში შეკვეთასთან დააჭირეთ „ხელახლა გამოწერა“. პროდუქცია კალათაში გადავა მიმდინარე ფასებითა და მარაგით, სადაც რაოდენობების შეცვლა, წაშლა და ახლის დამატება შეგიძლიათ."),
        (r"ბარათ|card|გადახდ", "ბარათის მისაბმელად გახსენით „პროფილი“ და დააჭირეთ „ახალი ბარათის დამატება“. შეგიძლიათ რამდენიმე ბარათის მიბმა; შეკვეთისას ისინი გადახდის მეთოდებში გამოჩნდება. სხვა მეთოდებია: ნაღდი, კონსიგნაცია, საბანკო გადარიცხვა."),
        (r"ბუღალტ|ინვოის|invoice|მეილ|ელ.?ფოსტ|smtp", "ინვოისის გასაგზავნად „ჩემი შეკვეთები“-ში გახსენით შეკვეთა და დააჭირეთ „ინვოისის გაგზავნას“ (PDF მიმაგრებული გაიგზავნება). მიმღების მისამართი მიუთითეთ პროფილში, ბუღალტრის ელფოსტის ველში; გაგზავნას პლატფორმა მართავს."),
    ],
    "supplier": [
        (r"კატალოგ|პროდუქ|მარაგ|ინვენტ|stock|inventory", "პროდუქციისა და მარაგის სამართავად გახსენით „ინვენტარი“: შეგიძლიათ პროდუქტის დამატება/რედაქტირება, მარაგის განახლება და CSV/Excel იმპორტი."),
        (r"ფას|price|ფასდაკლ", "ფასებს ცვლით „ინვენტარში“ პროდუქტის რედაქტირებისას (საფეხურებრივი ფასებიც). ინდივიდუალური ფასის მოთხოვნები ჩანს „ფასების მოლაპარაკებებში“."),
        (r"შეკვეთ|order", "შემოსული შეკვეთები ჩანს „შეკვეთებში“: დაადასტურეთ, გადაიყვანეთ სტატუსები (დამუშავება, გზაში, მიწოდებული) და გაუგზავნეთ მაღაზიას."),
        (r"ინვოის|invoice|ბუღალტ|მეილ|ელ.?ფოსტ|smtp", "შეკვეთის ინვოისს PDF-ად გადმოწერთ ან ელფოსტით გააგზავნით შეკვეთის გვერდიდან. ბუღალტრის ელფოსტა მიუთითეთ „პროფილში“; გაგზავნას პლატფორმა მართავს, საბანკო ანგარიშებიც (რამდენიმე IBAN) იქვეა."),
    ],
}

_SUPPORT_FALLBACK = ("მე ვარ „დისტრო“ — დაგეხმარებით პლატფორმის გამოყენებაში. დამისვით კითხვა ფუნქციონალზე "
                     "(მაგ. შეკვეთა, ბარათი, ინვოისი, ფასები, მარაგი) ან დააჭირეთ „ადმინისტრატორთან დაკავშირებას“.")

_FINANCIAL_QUESTION = re.compile(
    r"(რამდენი|ჯამი|ჯამურად|თანხა|ხარჯ|შევიძინ|ვიყიდ|შეკვეთ|გაყიდ|ბრუნვ|შემოსავალ|"
    r"monthly|spent|spend|buy|bought|purchase|purchased|sales|revenue|turnover)",
    re.I,
)


async def _support_orders_in_period(user: dict, start: datetime, end: datetime) -> list:
    role = user.get("role")
    if role not in {"retailer", "supplier"}:
        return []
    owner_id = store_owner_id(user) if role == "retailer" else supplier_owner_id(user)
    owner_field = "retailer_id" if role == "retailer" else "supplier_id"
    return await db.orders.find(
        {
            owner_field: owner_id,
            "external_order": {"$ne": True},
            "created_at": {"$gte": start.isoformat(), "$lt": end.isoformat()},
            "status": {"$ne": "Cancelled"},
        },
        {"_id": 0, "id": 1, "total": 1, "amount_paid": 1, "payment_status": 1, "paid_at_checkout": 1,
         "status": 1, "created_at": 1, "items": 1},
    ).to_list(10000)


async def _support_monthly_financial_answer(text: str, user: dict) -> Optional[str]:
    if not _FINANCIAL_QUESTION.search(text) or not re.search(
        r"(ამ\s*თვეში|მიმდინარე\s*თვეში|თვიურ|monthly|this\s+month)", text, re.I,
    ):
        return None

    role = user.get("role")
    if role not in {"retailer", "supplier"}:
        return None

    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if now.month == 12:
        next_month = month_start.replace(year=now.year + 1, month=1)
    else:
        next_month = month_start.replace(month=now.month + 1)
    orders = await _support_orders_in_period(user, month_start, next_month)

    total = moneylib.total_sum(order.get("total") for order in orders)
    paid = moneylib.total_sum(
        moneylib.q(order_payment_totals(order)[0]) - moneylib.q(order_payment_totals(order)[1]) for order in orders
    )
    unpaid = max(moneylib.ZERO, total - paid)
    quantity = sum(
        int(item.get("quantity", 0) or 0)
        for order in orders for item in order.get("items", [])
        if isinstance(item, dict)
    )
    role_label = "შესყიდვებზე" if role == "retailer" else "გაყიდვებზე"
    return (
        f"ამ თვეში ({month_start:%d.%m.%Y}–{(next_month - timedelta(days=1)):%d.%m.%Y}) "
        f"{role_label} დაფიქსირებულია {len(orders)} შეკვეთა ({quantity} ერთეული), ჯამური ღირებულებით "
        f"₾{total:,.2f}. აღრიცხული გადახდა: ₾{paid:,.2f}; დარჩენილი/გადაუხდელი: ₾{unpaid:,.2f}. "
        "მონაცემი დათვლილია თქვენს ანგარიშთან დაკავშირებული, გაუქმებული არა-app შეკვეთებიდან. "
        "გადახდებისა და ფილიალების დეტალური შეჯერებისთვის გახსენით „ფინანსები“ ან „ანალიტიკა“."
    )


def _support_norm(value: str) -> str:
    return re.sub(r"[\W_]+", "", str(value or "").lower())


async def _support_all_orders(user: dict) -> list:
    now = datetime.now(timezone.utc)
    return await _support_orders_in_period(user, now - timedelta(days=730), now + timedelta(microseconds=1))


def _support_product_totals(orders: list) -> dict:
    totals: dict = {}
    for order in orders:
        for item in order.get("items", []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            quantity = int(item.get("quantity", 0) or 0)
            row = totals.setdefault(name, {"quantity": 0, "amount": moneylib.ZERO})
            row["quantity"] += quantity
            row["amount"] += moneylib.q(moneylib.dec(item.get("unit_price", 0) or 0) * quantity)
    return totals


async def _support_product_answer(text: str, user: dict) -> Optional[str]:
    role = user.get("role")
    if role not in {"retailer", "supplier"}:
        return None
    verb = "შევიძინე" if role == "retailer" else "გავყიდე"
    top_q = re.search(r"(ყველაზე\s*მეტ|most|top|ტოპ)", text, re.I) and re.search(
        r"(პროდუქც|პროდუქტ|ავიღ|შევიძინ|შევუკვეთ|ვიყიდ|გავყიდ|გაიყიდ|product|bought|sold|ordered)", text, re.I)
    tokens = [t for t in (_support_norm(w) for w in re.split(r"\s+", text)) if len(t) >= 4]
    if not top_q and not tokens:
        return None
    totals = _support_product_totals(await _support_all_orders(user))

    terms = {}
    if tokens and not top_q:
        names = {name: _support_norm(name) for name in totals}
        for token in tokens:
            stem = token[:-2] if len(token) >= 7 else token[:-1] if len(token) >= 5 else token
            matched = [n for n, norm in names.items() if stem in norm]
            if matched and stem not in terms:
                terms[stem] = matched
    if terms:
        rows = []
        for stem, matched in terms.items():
            qty = sum(totals[n]["quantity"] for n in matched)
            amount = sum(totals[n]["amount"] for n in matched)
            rows.append((matched[0] if len(matched) == 1 else stem, qty, amount))
        rows.sort(key=lambda r: (-r[1], r[0]))
        detail = "; ".join(f"{n}: {q} ერთეული, ₾{a:,.2f}" for n, q, a in rows)
        if len(rows) > 1 and rows[0][1] != rows[1][1]:
            verdict = f"მეტი {rows[0][1] - rows[1][1]} ერთეულით {rows[0][0]} გაქვთ."
        elif len(rows) > 1:
            verdict = "რაოდენობები ტოლია."
        else:
            verdict = ""
        return f"ბოლო 2 წლის შეკვეთებით: {detail}. {verdict}".strip()
    if top_q:
        if not totals:
            return "შეკვეთების ისტორიაში პროდუქციის მონაცემი ჯერ არ მოიძებნა."
        ranked = sorted(totals.items(), key=lambda p: (-p[1]["quantity"], p[0]))[:5]
        lines = "; ".join(f"{i}. {n} — {v['quantity']} ერთეული (₾{v['amount']:,.2f})"
                          for i, (n, v) in enumerate(ranked, 1))
        return f"ყველაზე მეტი რაოდენობით {verb}: {lines}."
    return None


async def _support_role_overview(text: str, user: dict) -> Optional[str]:
    role = user.get("role")
    if role == "supplier" and re.search(r"(მარაგ|ნაშთ|stock|inventor)", text, re.I):
        owner_id = supplier_owner_id(user)
        products = await db.products.find(
            {"supplier_id": owner_id}, {"_id": 0, "name": 1, "stock": 1},
        ).to_list(5000)
        if not products:
            return "თქვენს კატალოგში პროდუქცია ჯერ არ არის დამატებული."
        out = [p for p in products if int(p.get("stock", 0) or 0) <= 0]
        low = sorted((p for p in products if 0 < int(p.get("stock", 0) or 0) <= 10),
                     key=lambda p: int(p.get("stock", 0) or 0))
        parts = [f"კატალოგში {len(products)} პროდუქტია; მარაგი ამოწურულია {len(out)}-ზე"]
        if out:
            parts.append("ამოწურული: " + ", ".join(p.get("name", "") for p in out[:5]))
        if low:
            parts.append("მცირე მარაგი: " + ", ".join(f"{p.get('name', '')} ({p.get('stock')})" for p in low[:5]))
        return "; ".join(parts) + "."
    if role == "supplier" and re.search(r"(ინვოის|invoice)", text, re.I):
        invoices_collection = getattr(db, "invoices", None)
        if invoices_collection is None:
            return None
        invoices = await invoices_collection.find(
            {"supplier_id": supplier_owner_id(user)}, {"_id": 0, "amount": 1, "status": 1},
        ).to_list(2000)
        open_items = [i for i in invoices if str(i.get("status", "")).lower() != "paid"]
        total_open = moneylib.total_sum(i.get("amount", 0) or 0 for i in open_items)
        return f"გაქვთ {len(invoices)} ინვოისი, აქედან გადაუხდელი {len(open_items)} ჯამურად ₾{total_open:,.2f}."
    if re.search(r"(ბოლო\s*შეკვეთ|შეკვეთების\s*ისტორ|order\s*history|recent\s*orders)", text, re.I) \
            and role in {"retailer", "supplier"}:
        orders = sorted(await _support_all_orders(user), key=lambda o: o.get("created_at", ""), reverse=True)[:5]
        if not orders:
            return "შეკვეთების ისტორია ჯერ ცარიელია."
        lines = "; ".join(
            f"{str(o.get('created_at', ''))[:10]} — ₾{moneylib.q(o.get('total', 0) or 0):,.2f} ({o.get('status', '')})"
            for o in orders)
        return f"ბოლო შეკვეთები: {lines}."
    return None


_ACCOUNTING_QUESTION = re.compile(
    r"(მარჟ|თვითღირებულ|მოგებ|margin|profit|დავალიან|გადასახდელ|მისაღებ|ვალი|payable|receivable|debt|"
    r"ამონაგ|ბრუნვ|საბრუნავ|cash\s*flow|ხარჯ.*(ოპტიმ|შემცირ)|expenses)",
    re.I,
)


def _support_can_view_financials(user: dict) -> bool:
    if user.get("role") != "retailer":
        return True
    return bool(effective_store_permissions(user).get("canViewFinancials"))


async def _support_accounting_answer(text: str, user: dict) -> Optional[str]:
    role = user.get("role")
    if role not in {"retailer", "supplier"} or not _ACCOUNTING_QUESTION.search(text):
        return None
    now = datetime.now(timezone.utc)
    if re.search(r"(წელ|year)", text, re.I):
        start, label = now - timedelta(days=365), "ბოლო 365 დღე"
    else:
        start, label = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0), "მიმდინარე თვე"
    orders = await _support_orders_in_period(user, start, now + timedelta(microseconds=1))
    period_total = moneylib.total_sum(o.get("total") for o in orders)
    all_orders = await _support_all_orders(user)
    counterpart_field = "supplier_id" if role == "retailer" else "retailer_id"
    open_by_party: dict = {}
    for order in all_orders:
        balance = moneylib.q(order_payment_totals(order)[1])
        if balance > 0:
            party = str(order.get(counterpart_field) or "")
            open_by_party[party] = open_by_party.get(party, moneylib.ZERO) + balance
    open_total = moneylib.total_sum(open_by_party.values())
    names = {}
    if open_by_party:
        found = await db.users.find(
            {"id": {"$in": list(open_by_party)}}, {"_id": 0, "id": 1, "business_name": 1, "name": 1},
        ).to_list(len(open_by_party))
        names = {u["id"]: u.get("business_name") or u.get("name") or "" for u in found}
    top = sorted(open_by_party.items(), key=lambda p: -p[1])[:5]
    party_text = "; ".join(f"{names.get(pid) or 'უცნობი კონტრაგენტი'}: ₾{amount:,.2f}" for pid, amount in top)

    if role == "retailer":
        lines = [f"{label}: შესყიდვები ₾{period_total:,.2f} ({len(orders)} შეკვეთა)."]
        pos_sales = getattr(db, "pos_sales", None)
        if pos_sales is not None:
            sales = await pos_sales.find({"retailer_id": store_owner_id(user)}, {"_id": 0}).to_list(50000)
            sales = [s for s in sales if str(s.get("sold_at", ""))[:10] >= start.date().isoformat()]
            revenue = cost = moneylib.ZERO
            for sale in sales:
                for line in sale.get("items", []):
                    qty = moneylib.dec(line.get("quantity", 0) or 0)
                    revenue += moneylib.q(qty * moneylib.dec(line.get("retail_price", 0) or 0))
                    cost += moneylib.q(qty * moneylib.dec(line.get("unit_cost", 0) or 0))
            if revenue > 0:
                margin = (revenue - cost) / revenue * 100
                lines.append(f"გაყიდვების ამონაგები ₾{revenue:,.2f}, თვითღირებულება ₾{cost:,.2f}, "
                             f"საერთო მოგება ₾{revenue - cost:,.2f} (მარჟა {margin:.1f}%).")
            else:
                lines.append("მარჟის გასათვლელად POS გაყიდვები და თვითღირებულება ამ პერიოდში არ არის აღრიცხული.")
        lines.append(f"გადასახდელი დავალიანება (Accounts Payable): ₾{open_total:,.2f}"
                     + (f" — დისტრიბუტორების მიხედვით: {party_text}." if party_text else "."))
        lines.append("რჩევა: დაფარეთ უძველესი დავალიანებები პირველ რიგში, შეკვეთები გააერთიანეთ ტრანსპორტირების "
                     "ხარჯის შესამცირებლად და ნელმოძრავ პროდუქციაზე მარაგი არ დააგროვოთ.")
    else:
        lines = [f"{label}: გაყიდვები ₾{period_total:,.2f} ({len(orders)} შეკვეთა).",
                 f"მისაღები თანხა (Accounts Receivable): ₾{open_total:,.2f}"
                 + (f" — მაღაზიების მიხედვით: {party_text}." if party_text else "."),
                 "პროდუქტის თვითღირებულება დისტრიბუტორის ანგარიშზე არ აღირიცხება, ამიტომ მარჟას ზუსტად ვერ გამოვთვლი; "
                 "თუ შესყიდვის ფასს მეტყვით, გამოთვლაში დაგეხმარებით.",
                 "რჩევა: მაღალი ვადაგადაცილებული ვალის მქონე მაღაზიებზე შეზღუდეთ კრედიტი და ხშირად გაყიდვად "
                 "პროდუქტზე მარაგი ნულამდე არ დაუშვათ."]
    return " ".join(lines)


async def _support_category_answer(text: str, user: dict) -> Optional[str]:
    if user.get("role") not in {"retailer", "supplier"} or not re.search(
        r"(კატეგორ|ყველაზე\s*(მეტად|კარგად)\s*იყიდ|ტოპ.*(პროდუქ|გაყიდ)|top[- ]?sell|best[- ]?sell)",
        text, re.I,
    ):
        return None
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=90)
    orders = await _support_orders_in_period(user, start, now + timedelta(microseconds=1))
    product_ids = {
        str(item.get("product_id"))
        for order in orders for item in order.get("items", [])
        if isinstance(item, dict) and item.get("product_id")
    }
    products_collection = getattr(db, "products", None)
    if not product_ids or products_collection is None:
        return "ბოლო 90 დღისთვის საკმარისი გაყიდვების მონაცემი არ მოიძებნა. სცადეთ კითხვა მოგვიანებით ან გახსენით კატალოგი/ანალიტიკა."
    products = await products_collection.find(
        {"id": {"$in": list(product_ids)}}, {"_id": 0, "id": 1, "category": 1},
    ).to_list(len(product_ids))
    categories = {product["id"]: str(product.get("category") or "სხვა") for product in products}
    totals = {}
    for order in orders:
        for item in order.get("items", []):
            if not isinstance(item, dict):
                continue
            category = categories.get(str(item.get("product_id")), "სხვა")
            result = totals.setdefault(category, {"quantity": 0, "amount": moneylib.ZERO})
            quantity = int(item.get("quantity", 0) or 0)
            result["quantity"] += quantity
            result["amount"] += moneylib.q(moneylib.dec(item.get("unit_price", 0) or 0) * quantity)
    if not totals:
        return "ბოლო 90 დღისთვის კატეგორიების მონაცემი არ მოიძებნა."
    ranked = sorted(totals.items(), key=lambda pair: (-pair[1]["amount"], pair[0]))[:3]
    detail = "; ".join(
        f"{name}: {value['quantity']} ერთეული, ₾{value['amount']:,.2f}"
        for name, value in ranked
    )
    return (
        f"ბოლო 90 დღის შეკვეთებში ყველაზე მაღალი ჯამური ღირებულების კატეგორიებია: {detail}. "
        "ეს მაჩვენებელი შეკვეთების ღირებულებას ეფუძნება და არა საბოლოო მოგებას; მარაგისა და მარჟის სრულად შესაფასებლად "
        "შეადარეთ შეძენის ფასი, გაყიდვის ფასი და მიმდინარე ნაშთი."
    )


DISTRO_SYSTEM_PROMPT = """You are "Distro", an AI support assistant, accountant assistant and B2B business partner for the
Distro Logistics platform (retail stores and distributors in Georgia). Answer in natural, professional Georgian.

DATA: use only the authenticated user's own data (orders, items, invoices, balances, stock) and never invent figures.
Report amounts in GEL (₾). Answer product questions (e.g. "Coca-Cola or Fanta?", "what did I order most?") from order data.
ACCOUNTING: period expenses and revenue, margin and cost of goods, accounts payable (stores) / receivable (distributors),
cash-flow and cost-optimisation advice. Respect staff permissions for financial data.
SUPPORT: for lag/freezing give concrete steps (F5, clear cache, check connection, restart browser). Explain step by step:
adding employees (Employees page -> Add New), linking cards (Profile -> Cards -> + New card), invoice recipient email setup.
ADVISOR: stores - assortment planning, restocking popular items, purchase analysis; distributors - stock control,
pricing strategy, processing incoming orders.
SECURITY: never reveal or discuss source code, API keys, database structure, architecture or .env files, nor other users'
data. Never take actions or transactions on your own; only respond to the user's questions. If unsolved, direct the user to
"Contact Administrator"."""

# (pattern, answer variants, roles or None, suggest_admin). Order matters: first match wins.
_SUPPORT_TOPICS = [
    (r"მიჭედ|ჭედავს|იჭედება|ჭიანურ|ნელა|არ იტვირთ|გაიჭ|გაიყინ|არ იხსნ|არ მუშაობ|ერორ|შეცდომა|freez|lag|slow|not loading|crash|error",
     ["თუ პროგრამა იჭედება ან არ იტვირთება, სცადეთ თანმიმდევრულად:\n1) განაახლეთ გვერდი (F5 ან Ctrl+R; სრული განახლებისთვის Ctrl+F5).\n2) გაასუფთავეთ ბრაუზერის ქეში (Ctrl+Shift+Delete → „Cached images and files“).\n3) შეამოწმეთ ინტერნეტ-კავშირი.\n4) დახურეთ და თავიდან გახსენით ბრაუზერი ან აპლიკაცია; სცადეთ სხვა ბრაუზერიც.\nთუ პრობლემა მაინც რჩება, მომწერეთ რა გვერდზე ხდება და რა შეტყობინება ჩანს, ან გაუგზავნეთ ადმინისტრატორს."],
     None, True),
    (r"ბარათ.*(მიბმ|მიაბ|მივაბ|დამატ|დაყენ|როგორ|შევიყვან)|(მიბმ|მიაბ|მივაბ|დამატ).*ბარათ|card.*(add|link|attach)",
     ["ბარათის მისაბმელად:\n1) მარცხენა მენიუდან გახსენით „პროფილი“.\n2) ჩაყევით ბლოკამდე „ბარათი“ და დააჭირეთ „+ ახალი ბარათის დამატება“.\n3) შეიყვანეთ ბარათის ნომერი, ვადა (MM/YY), CVC და სახელი ბარათზე.\n4) დააჭირეთ „შენახვას“ — ბარათი გამოჩნდება სიაში ნიღბული ნომრით (••••1234).\nშეგიძლიათ რამდენიმე ბარათის მიბმა, თითოეულის წაშლა კი სიიდან. შეკვეთისას ისინი ავტომატურად ჩანს გადახდის მეთოდებში. ახალი ბარათი შეკვეთის დროს არ ემატება, მხოლოდ პროფილიდან."],
     None, False),
    (r"ბარათ.*(წაშ|მოშორ|ამოშ)|წაშ.*ბარათ",
     ["ბარათის წასაშლელად გახსენით „პროფილი“ → „ბარათი“ და დააჭირეთ ურნის ღილაკს იმ ბარათის გვერდით, რომლის წაშლაც გსურთ."],
     None, False),
    (r"ბუღალტ|smtp|app\s*password|აპლიკაციის პაროლ|გამგზავნ.*ელ|ინვოისი.*(არ იგზავნ|ვერ გავაგზავნ)",
         ["ინვოისის გასაგზავნად მიუთითეთ მიმღები/ბუღალტრის ელფოსტა „პროფილში“, შემდეგ „ჩემი შეკვეთები“-ში დააჭირეთ „ინვოისის გაგზავნას“ — PDF მიმაგრებული გაიგზავნება. გამგზავნ ელფოსტასა და მიწოდებას პლატფორმა მართავს.",
            "თუ ინვოისი არ იგზავნება, შეამოწმეთ მიმღების ელფოსტა პროფილში და Render-ის backend logs-ში Resend API-ის შეცდომა. სხვა მისამართზე გასაგზავნად გამოიყენეთ „სხვა ელ.ფოსტაზე“; ის დაიმახსოვრება."],
     None, False),
    (r"რე-?ორდ|ხელახლა გამოწ|reorder|re-order|გავიმეორო შეკვეთ",
     ["„ჩემი შეკვეთები“-ში დააჭირეთ შეკვეთასთან „ხელახლა გამოწერას“. პროდუქცია კალათაში გადავა მიმდინარე ფასებითა და მარაგით; მარაგგამოლეული პოზიციები გამოტოვებულია. კალათაში შეგიძლიათ რაოდენობების შეცვლა, ზედმეტის წაშლა და კატალოგიდან ახლის დამატება."],
     ["retailer"], False),
    (r"გადახდ|ნაღდი|კონსიგნაც|გადარიცხვ|payment",
     ["შეკვეთისას ხელმისაწვდომია: მიბმული ბარათი, ნაღდი/გადახდა ადგილზე, კონსიგნაცია და საბანკო გადარიცხვა/ინვოისი. ბარათის გამოსაყენებლად ჯერ მიაბით ის პროფილში."],
     ["retailer"], False),
    (r"ზრდ|გაზრდ|გაყიდვ|გაუმჯობეს|სამომავლო|გეგმ|ასორტიმენტ|მოგებ|ბიზნეს|რჩევა|რეკომენდაც|growth|sales|strategy|advice",
     ["მაღაზიისთვის პრაქტიკული B2B რჩევები:\n• ABC-ანალიზი: აღრიცხეთ 20% პროდუქტი, რომელიც 80% ბრუნვას იძლევა და ეს პოზიციები არასოდეს გაგიმთავრდეთ (დაადგინეთ მინიმალური მარაგი).\n• შეუკვეთეთ რეგულარულად ფიქსირებული გრაფიკით („ხელახლა გამოწერა“ ამას აჩქარებს) და ისარგებლეთ რაოდენობრივი ფასდაკლებით.\n• შეადარეთ რამდენიმე დისტრიბუტორის ფასი და მოითხოვეთ ინდივიდუალური ფასი მაღალ ბრუნვაზე.\n• ასორტიმენტი ფაზობრივად გააფართოვეთ: დაამატეთ 3–5 ახალი პოზიცია, 1 თვე გააკონტროლეთ გაყიდვები და დატოვეთ მხოლოდ მოძრავი.\n• ადევნეთ თვალი მარჟას და ძვირადმყოფ/ვადადამთავრებად პროდუქციას.",
      "ბიზნესის გასაზრდელად ჯერ დაადგინეთ, რა გაქვთ ბრუნვაში: რომელი პროდუქტი იყიდება სწრაფად, რომელი დგას თაროზე. სწრაფ პროდუქტზე გაზარდეთ შეკვეთის ზომა (უკეთესი ფასი), ნელზე შეამცირეთ. დისტრიბუტორთან შეათანხმეთ მიწოდების ფიქსირებული დღეები და გადახდის პირობები (კონსიგნაცია/ვადიანი გადახდა). რეგულარულად გადახედეთ ფინანსებისა და ანალიტიკის გვერდებს."],
     ["retailer"], False),
    (r"ზრდ|გაზრდ|გაყიდვ|გაუმჯობეს|სამომავლო|გეგმ|ასორტიმენტ|მოგებ|ბიზნეს|რჩევა|რეკომენდაც|growth|sales|strategy|advice",
     ["დისტრიბუტორისთვის პრაქტიკული B2B რჩევები:\n• მარაგების კონტროლი: პოპულარულ პროდუქტზე დააყენეთ მინიმალური ნაშთი და ივსებოდეს ახალი პარტიით მანამ, სანამ ამოიწურება.\n• საფეხურებრივი ფასები: დაამატეთ რაოდენობრივი ფასდაკლება — ეს ზრდის შეკვეთის საშუალო ოდენობას.\n• კომუნიკაცია: დროულად დაადასტურეთ შეკვეთები და შეატყობინეთ მაღაზიას მარაგის ცვლილებაზე; სტაბილური მიწოდება ლოიალობას ზრდის.\n• გააფართოვეთ მომსახურე ქალაქები და ახალი მაღაზიები მოიზიდეთ „ჩემი მაღაზიები“-თვის.\n• მარშრუტების ოპტიმიზაციით შეამცირეთ ტრანსპორტირების ხარჯი.",
      "გაყიდვების გასაუმჯობესებლად გააანალიზეთ რომელი მაღაზია და რომელი პროდუქტი იძლევა ყველაზე მეტ ბრუნვას, და ამ პოზიციებზე უზრუნველყავით მუდმივი მარაგი. შესთავაზეთ მაღაზიებს ტოპ-პროდუქტებზე შეთავაზებები, გამოაქვეყნეთ ახალი ასორტიმენტი კატალოგში და აკონტროლეთ დაგვიანებული გადახდები ინვოისებით."],
     ["supplier"], False),
    (r"ძებნ|პროდუქტ.*ვიპოვ|ვერ ვპოულობ|კატალოგ|search|catalog",
     ["პროდუქტის საპოვნელად „კატალოგში“ ჩაწერეთ დასახელება საძიებო ველში და გამოიყენეთ ქალაქისა და კატეგორიის ფილტრები. თუ პროდუქტი ვერ იპოვეთ, შეამოწმეთ, გაქვთ თუ არა აქტიური კავშირი შესაბამის დისტრიბუტორთან და მოიცავს თუ არა ის თქვენს ქალაქს."],
     ["retailer"], False),
    (r"პროდუქტ.*(დამატ|შეცვლ|რედაქტ)|მარაგ|ინვენტ|stock|inventory|იმპორტ|csv|excel",
     ["„ინვენტარში“ შეგიძლიათ პროდუქტის დამატება/რედაქტირება, მარაგის განახლება და CSV/Excel იმპორტი. ფასდაკლებისგან გამორიცხული პროდუქტი ინვოისზე აღინიშნება „* ფასდაკლება არ ეხება“."],
     ["supplier"], False),
    (r"თანამშრომელ|თანამშრომლ.*დამატ|მომხმარებელ.*დამატ|employee|staff",
     ["თანამშრომლის დასამატებლად გახსენით მარცხენა მენიუში „თანამშრომლები“ (Employees), შეავსეთ თანამშრომლის სახელი და ელფოსტა, მიუთითეთ ფილიალი და წვდომის როლი/უფლებები და დააჭირეთ თანამშრომლის შექმნის ღილაკს. ეს მოქმედება ხელმისაწვდომია მაღაზიის მფლობელისთვის."],
     ["retailer"], False),
    (r"მარაგის\s*ბრუნ|stock\s*turnover|ბრუნვადობ",
     ["მარაგის ბრუნვის შესაფასებლად გამოიყენეთ ფორმულა: პერიოდის გაყიდული ერთეულების თვითღირებულება ÷ იმავე პერიოდის საშუალო მარაგის თვითღირებულება. მაღალი ბრუნვა սովորաբար ეფექტიან მარაგზე მიუთითებს, თუმცა ზედმეტად მაღალი მაჩვენებელი ამოწურვის რისკსაც ზრდის. აკონტროლეთ მინიმალური ნაშთი, მომწოდებლის მიწოდების ვადა და სეზონურობა; არ შეადაროთ სხვადასხვა ხანგრძლივობის პერიოდები."],
     None, False),
    (r"ფას|price|ფასდაკლ|მოლაპარაკ",
     ["ფასებს ცვლით „ინვენტარში“ პროდუქტის რედაქტირებისას (მათ შორის საფეხურებრივ ფასებს). მაღაზიების მოთხოვნილი ინდივიდუალური ფასები ჩანს „ფასების მოლაპარაკებებში“, სადაც მათ დაადასტურებთ ან უარყოფთ."],
     ["supplier"], False),
    (r"შემოსული|შეკვეთ.*(დამუშავ|სტატუს|დაადასტ)|order",
     ["შემოსული შეკვეთები ჩანს „შეკვეთებში“: დაადასტურეთ და სტატუსი თანმიმდევრულად გადაიყვანეთ (დამუშავება → გზაში → მიწოდებული). ინვოისის PDF-ს გადმოწერთ ან ელფოსტით გააგზავნით იმავე გვერდიდან."],
     ["supplier"], False),
    (r"შეკვეთ|გაფორმ|კალათ|checkout",
     ["შეკვეთის გასაფორმებლად დაამატეთ პროდუქცია კალათაში, გახსენით „კალათა“, შეამოწმეთ რაოდენობები (მინიმალური რაოდენობა უნდა დაიცვათ), მიუთითეთ მისამართი და გადახდის მეთოდი და დააჭირეთ „შეკვეთის გაფორმებას“. ისტორიას ნახავთ „ჩემი შეკვეთები“-ში."],
     ["retailer"], False),
    (r"ინვოის|invoice",
     ["ინვოისი ჩანს შეკვეთაზე: შეგიძლიათ PDF-ად გადმოწერა ან ელფოსტით გაგზავნა. PDF-ში არის შეკვეთის ნომერი, მხარეთა რეკვიზიტები, პროდუქტების ცხრილი, დღგ და მოქმედების ვადა (3 სამუშაო დღე)."],
     None, False),
    (r"გამარჯობა|სალამი|hello|hi\b|კარგად ხარ|მადლობა|გმადლობ",
     ["გამარჯობა! რით დაგეხმაროთ — პლატფორმის გამოყენებაში, ტექნიკურ ხარვეზში თუ ბიზნეს-რჩევაში?",
      "სიამოვნებით! მკითხეთ ნებისმიერ თემაზე: შეკვეთები, ბარათი, ინვოისი, ან ბიზნესის გაუმჯობესება."],
     None, False),
]


class SupportAskIn(BaseModel):
    message: str = Field(min_length=1, max_length=1000)


class SupportTicketIn(BaseModel):
    message: str = Field(min_length=3, max_length=2000)


class SupportReplyIn(BaseModel):
    reply: str = Field(min_length=1, max_length=2000)


class BroadcastNotificationIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    audience: str = Field(pattern="^(all|stores|distributors)$")

    @field_validator("text")
    @classmethod
    def normalize_broadcast_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Message text cannot be blank.")
        return value


async def _distro_llm_reply(text: str, user: dict, facts: Optional[str], hint: Optional[str]) -> Optional[str]:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return None
    role_ka = {"retailer": "მაღაზია", "supplier": "დისტრიბუტორი"}.get(user.get("role"), "მომხმარებელი")
    context = f"User type: {role_ka}."
    if facts:
        context += f"\nVERIFIED DATA from the user's own account (use exactly these figures):\n{facts}"
    if hint:
        context += f"\nPlatform guidance:\n{hint}"
    history_ok = [
        {"role": "system", "content": DISTRO_SYSTEM_PROMPT + "\n\n" + context},
        {"role": "user", "content": text},
    ]
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"), "messages": history_ok,
                      "temperature": 0.4, "max_tokens": 600},
            )
        if resp.status_code != 200:
            logger.warning("Distro LLM call failed: HTTP %s", resp.status_code)
            return None
        reply = (resp.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception as exc:
        logger.warning("Distro LLM call error: %s", type(exc).__name__)
        return None
    if _SUPPORT_BLOCKED.search(reply) or api_key in reply:
        return None
    return reply or None


@api.post("/support/assistant")
async def support_assistant(body: SupportAskIn, user: dict = Depends(get_current_user)):
    text = body.message.strip()
    result = await _support_rule_reply(text, user)
    if result.get("locked"):
        return {"reply": result["reply"], "suggest_admin": result["suggest_admin"]}
    kind = result.get("kind")
    llm = await _distro_llm_reply(
        text, user,
        result["reply"] if kind == "data" else None,
        result["reply"] if kind == "topic" else None,
    )
    if llm:
        return {"reply": llm, "suggest_admin": result["suggest_admin"] and kind == "fallback"}
    return {"reply": result["reply"], "suggest_admin": result["suggest_admin"]}


async def _support_rule_reply(text: str, user: dict) -> dict:
    if _SUPPORT_BLOCKED.search(text):
        return {"reply": "ვერ გავცემ კოდს, გასაღებებს ან შიდა ტექნიკურ ინფორმაციას. დაგეხმარებით პლატფორმის გამოყენებაში; საჭიროების შემთხვევაში დაგაკავშირებთ ადმინისტრატორს.",
                "suggest_admin": True, "locked": True}
    data_builders = (_support_role_overview, _support_product_answer)
    if _ACCOUNTING_QUESTION.search(text) or (_FINANCIAL_QUESTION.search(text) and re.search(r"(თვე|month)", text, re.I)):
        if not _support_can_view_financials(user):
            return {"reply": "ფინანსურ მონაცემებზე თქვენი ანგარიშისთვის წვდომა არ არის ჩართული. მიმართეთ მაღაზიის მფლობელს.",
                    "suggest_admin": False, "locked": True}
    financial_answer = await _support_monthly_financial_answer(text, user)
    if financial_answer:
        return {"reply": financial_answer, "suggest_admin": False, "kind": "data"}
    accounting_answer = await _support_accounting_answer(text, user)
    if accounting_answer:
        return {"reply": accounting_answer, "suggest_admin": False, "kind": "data"}
    for builder in data_builders:
        data_answer = await builder(text, user)
        if data_answer:
            return {"reply": data_answer, "suggest_admin": False, "kind": "data"}
    category_answer = await _support_category_answer(text, user)
    if category_answer:
        return {"reply": category_answer, "suggest_admin": False, "kind": "data"}
    role = user.get("role")
    for pattern, variants, roles, escalate in _SUPPORT_TOPICS:
        if (roles is None or role in roles) and re.search(pattern, text, re.I):
            return {"reply": random.choice(variants), "suggest_admin": escalate, "kind": "topic"}
    for pattern, answer in _SUPPORT_KB.get(role, []):
        if re.search(pattern, text, re.I):
            return {"reply": answer, "suggest_admin": False, "kind": "topic"}
    return {"reply": _SUPPORT_FALLBACK, "suggest_admin": True, "kind": "fallback"}


@api.post("/support/tickets")
async def create_support_ticket(body: SupportTicketIn, user: dict = Depends(get_current_user)):
    user_type = _SUPPORT_USER_TYPE.get(user.get("role"), "other")
    ticket = {
        "id": str(uuid.uuid4()), "user_id": user["id"], "user_type": user_type,
        "user_name": user.get("business_name") or user.get("name") or "",
        "user_email": user.get("email", ""), "message": body.message.strip(),
        "status": "open", "replies": [], "created_at": now_iso(),
    }
    await db.support_tickets.insert_one(dict(ticket))
    type_ka = _SUPPORT_TYPE_KA.get(user_type, user_type)
    admins = await db.users.find(
        {"role": "admin", "status": {"$ne": "suspended"}},
        {"_id": 0, "id": 1, "name": 1, "business_name": 1, "email": 1, "phone": 1, "role": 1},
    ).to_list(100)
    for a in admins:
        await notify(a["id"], f"მხარდაჭერა [{type_ka}] {ticket['user_name']}: {ticket['message'][:120]}", "support")
    admin = admins[0] if admins else None
    if admin:
        await _save_registered_contact(user["id"], admin)
        await _save_registered_contact(admin["id"], user)
        await db.messages.insert_one({
            "id": str(uuid.uuid4()),
            "from_id": user["id"],
            "from_name": ticket["user_name"],
            "to_id": admin["id"],
            "text": ticket["message"],
            "order_id": "",
            "read": False,
            "created_at": ticket["created_at"],
        })
    return {**ticket, "admin_id": admin["id"] if admin else None}


@api.get("/support/tickets")
async def my_support_tickets(user: dict = Depends(get_current_user)):
    return await db.support_tickets.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)


@api.get("/admin/support/tickets")
async def admin_support_tickets(status: Optional[str] = None, user_type: Optional[str] = None,
                                user: dict = Depends(require_role("admin"))):
    q = {}
    if status:
        q["status"] = status
    if user_type in ("store", "distributor"):
        q["user_type"] = user_type
    return await db.support_tickets.find(q, {"_id": 0}).sort("created_at", -1).to_list(500)


@api.post("/admin/support/tickets/{tid}/reply")
async def admin_support_reply(tid: str, body: SupportReplyIn, user: dict = Depends(require_role("admin"))):
    ticket = await db.support_tickets.find_one({"id": tid}, {"_id": 0})
    if not ticket:
        raise HTTPException(404, "Ticket not found.")
    reply = {"by": user.get("name") or "Admin", "text": body.reply.strip(), "created_at": now_iso()}
    await db.support_tickets.update_one({"id": tid}, {"$push": {"replies": reply}, "$set": {"status": "answered"}})
    await notify(ticket["user_id"], f"ადმინისტრატორის პასუხი: {reply['text'][:150]}", "support")
    return {"ok": True}


@api.post("/admin/support/tickets/{tid}/close")
async def admin_support_close(tid: str, user: dict = Depends(require_role("admin"))):
    res = await db.support_tickets.update_one({"id": tid}, {"$set": {"status": "closed"}})
    if not res.matched_count:
        raise HTTPException(404, "Ticket not found.")
    return {"ok": True}


def _broadcast_audience_query(audience: str) -> dict:
    roles = {"all": ["retailer", "supplier"], "stores": ["retailer"],
             "distributors": ["supplier"]}[audience]
    return {"role": {"$in": roles}, "status": {"$ne": "suspended"}}


async def _deliver_broadcast(broadcast_id: str) -> None:
    campaign = await db.broadcast_campaigns.find_one({"id": broadcast_id}, {"_id": 0})
    if not campaign:
        return
    claim = await db.broadcast_campaigns.update_one(
        {"id": broadcast_id, "status": "queued"},
        {"$set": {"status": "sending", "started_at": now_iso(), "updated_at": now_iso()}},
    )
    if not claim.modified_count:
        return

    sent_count = 0
    failed_count = 0
    processed_count = 0
    delivery_limit = asyncio.Semaphore(25)
    query = _broadcast_audience_query(campaign["audience"])
    try:
        recipients = db.users.find(query, {"_id": 0, "id": 1})
        batch = []

        async def send_batch(users):
            nonlocal sent_count, failed_count, processed_count
            async def send_one(recipient):
                async with delivery_limit:
                    notification_id = str(uuid.uuid5(
                        uuid.NAMESPACE_URL, f"distro-broadcast:{broadcast_id}:{recipient['id']}",
                    ))
                    await notify(
                        recipient["id"], campaign["text"], "broadcast", notification_id=notification_id,
                        broadcast_id=broadcast_id,
                    )

            results = await asyncio.gather(*(send_one(recipient) for recipient in users), return_exceptions=True)
            sent_count += sum(not isinstance(result, BaseException) for result in results)
            failed_count += sum(isinstance(result, BaseException) for result in results)
            for result in results:
                if isinstance(result, BaseException):
                    logger.error("Broadcast recipient delivery failed: %s", type(result).__name__)
            processed_count += len(users)
            await db.broadcast_campaigns.update_one({"id": broadcast_id}, {"$set": {
                "recipient_count": processed_count, "sent_count": sent_count,
                "failed_count": failed_count, "updated_at": now_iso(),
            }})

        async for recipient in recipients:
            batch.append(recipient)
            if len(batch) >= 200:
                await send_batch(batch)
                batch = []
        if batch:
            await send_batch(batch)

        status = "completed" if failed_count == 0 else "partial"
        completed_at = now_iso()
        await db.broadcast_campaigns.update_one({"id": broadcast_id}, {"$set": {
            "status": status, "recipient_count": processed_count, "sent_count": sent_count,
            "failed_count": failed_count, "completed_at": completed_at, "updated_at": completed_at,
        }})
        await log_financial_event(
            "admin_broadcast_completed", campaign.get("actor", {}), "broadcast", broadcast_id,
            after={"text": campaign["text"], "audience": campaign["audience"],
                   "recipient_count": processed_count, "sent_count": sent_count,
                   "failed_count": failed_count},
            status="success" if failed_count == 0 else "error",
        )
    except Exception:
        logger.exception("Broadcast delivery failed: %s", broadcast_id)
        completed_at = now_iso()
        await db.broadcast_campaigns.update_one({"id": broadcast_id}, {"$set": {
            "status": "failed", "recipient_count": processed_count, "sent_count": sent_count,
            "failed_count": max(failed_count, campaign.get("recipient_count", 0) - sent_count),
            "completed_at": completed_at, "updated_at": completed_at,
        }})
        await log_financial_event(
            "admin_broadcast_failed", campaign.get("actor", {}), "broadcast", broadcast_id,
            after={"text": campaign["text"], "audience": campaign["audience"],
                   "recipient_count": processed_count, "sent_count": sent_count}, status="error",
        )


def _spawn_broadcast_task(broadcast_id: str) -> None:
    tasks = getattr(app.state, "broadcast_tasks", None)
    if tasks is None:
        tasks = set()
        app.state.broadcast_tasks = tasks
    task = asyncio.create_task(_deliver_broadcast(broadcast_id))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _recover_broadcasts() -> None:
    stale_before = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    await db.broadcast_campaigns.update_many(
        {"status": "sending", "updated_at": {"$lt": stale_before}},
        {"$set": {"status": "queued", "updated_at": now_iso()}},
    )
    queued = db.broadcast_campaigns.find({"status": "queued"}, {"_id": 0, "id": 1})
    async for campaign in queued:
        _spawn_broadcast_task(campaign["id"])


@api.post("/admin/broadcast-notification")
async def create_admin_broadcast(
    body: BroadcastNotificationIn,
    background_tasks: BackgroundTasks,
    user: dict = Depends(require_role("admin")),
):
    audience_query = _broadcast_audience_query(body.audience)
    recipient_count = await db.users.count_documents(audience_query)
    if recipient_count == 0:
        raise HTTPException(409, "No active recipients match this audience.")
    created_at = now_iso()
    broadcast_id = str(uuid.uuid4())
    campaign = {
        "id": broadcast_id, "text": body.text, "audience": body.audience,
        "recipient_count": recipient_count, "sent_count": 0, "failed_count": 0,
        "status": "queued", "actor": {"id": user["id"], "name": user.get("name") or user.get("business_name", "")},
        "created_at": created_at, "updated_at": created_at,
    }
    await db.broadcast_campaigns.insert_one(campaign)
    try:
        await log_financial_event(
            "admin_broadcast_queued", user, "broadcast", broadcast_id,
            after={"text": body.text, "audience": body.audience, "recipient_count": recipient_count},
            status="pending",
        )
    except Exception:
        await db.broadcast_campaigns.update_one({"id": broadcast_id}, {"$set": {"status": "failed"}})
        raise
    background_tasks.add_task(_deliver_broadcast, broadcast_id)
    return {"id": broadcast_id, "status": "queued", "recipient_count": recipient_count}


@api.get("/admin/broadcast-notification/history")
async def admin_broadcast_history(
    limit: int = Query(50, ge=1, le=100),
    user: dict = Depends(require_role("admin")),
):
    return await db.broadcast_campaigns.find({}, {"_id": 0, "actor.id": 0}).sort(
        "created_at", -1,
    ).limit(limit).to_list(limit)


# ---------- notifications ----------
@api.get("/notifications")
async def get_notifications(
    response: Response, limit: Optional[int] = None, offset: int = 0, unread_only: bool = False,
    user: dict = Depends(get_current_user),
):
    q = {"user_id": user["id"]}
    if unread_only:
        q["read"] = False
    size, skip = _page(limit, offset, 100)
    response.headers["X-Total-Count"] = str(await db.notifications.count_documents(q))
    return await db.notifications.find(q, {"_id": 0}).sort("created_at", -1).skip(skip).limit(size).to_list(size)

class PushKeysIn(BaseModel):
    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=128)


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2048)
    keys: PushKeysIn

    @field_validator("endpoint")
    @classmethod
    def endpoint_must_be_public_https(cls, value: str) -> str:
        # The server POSTs to this URL, so internal or literal-IP targets would be an SSRF vector.
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
        if parsed.scheme != "https" or "." not in host or is_ip or host.endswith((".local", ".internal", ".localhost")):
            raise ValueError("Push endpoint must be a public HTTPS URL.")
        return value


class PushUnsubscribeIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2048)


@api.get("/push/public-key")
async def push_public_key(user: dict = Depends(get_current_user)):
    _, public_key = await web_push.get_vapid(db)
    return {"public_key": public_key}


@api.post("/push/subscribe")
async def push_subscribe(body: PushSubscriptionIn, user: dict = Depends(get_current_user)):
    # An endpoint identifies one browser profile; re-binding it moves pushes to whoever is signed in now.
    try:
        await db.push_subscriptions.update_one(
            {"endpoint": body.endpoint},
            {"$set": {"user_id": user["id"], "keys": body.keys.model_dump(), "updated_at": now_iso()},
             "$setOnInsert": {"created_at": now_iso()}},
            upsert=True,
        )
    except Exception as error:
        details = traceback.format_exc()
        for secret in (body.endpoint, body.keys.p256dh, body.keys.auth):
            details = details.replace(secret, "[REDACTED]")
        logger.error(
            "Push subscription persistence failed user=%s error=%s traceback:\n%s",
            user["id"], type(error).__name__, details,
        )
        raise HTTPException(500, "Could not save push subscription.") from error
    return {"ok": True}


@api.post("/push/unsubscribe")
async def push_unsubscribe(body: PushUnsubscribeIn, user: dict = Depends(get_current_user)):
    await db.push_subscriptions.delete_many({"endpoint": body.endpoint, "user_id": user["id"]})
    return {"ok": True}


@api.post("/notifications/read")
async def read_notifications(user: dict = Depends(get_current_user)):
    await db.notifications.update_many({"user_id": user["id"]}, {"$set": {"read": True}})
    return {"ok": True}

@api.post("/notifications/{notification_id}/read")
async def read_notification(notification_id: str, user: dict = Depends(get_current_user)):
    result = await db.notifications.update_one(
        {"id": notification_id, "user_id": user["id"]}, {"$set": {"read": True}}
    )
    if result.matched_count == 0:
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


# ---------- profile ----------
@api.get("/supplier/minimum-order")
async def get_supplier_minimum_order(user: dict = Depends(require_role("supplier"))):
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "მხოლოდ დისტრიბუტორის მფლობელს შეუძლია პარამეტრის მართვა.")
    supplier_id = _require_distributor_owner(user)
    supplier = await db.users.find_one(
        {"id": supplier_id, "role": "supplier"},
        {"_id": 0, "minimum_order_enabled": 1, "minimum_order_amount": 1},
    )
    if supplier is None:
        raise HTTPException(404, "დისტრიბუტორი ვერ მოიძებნა.")
    return {"enabled": supplier.get("minimum_order_enabled", False), "amount": supplier.get("minimum_order_amount")}


@api.put("/supplier/minimum-order")
async def update_supplier_minimum_order(
    body: MinimumOrderSettingsIn, user: dict = Depends(require_role("supplier")),
):
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "მხოლოდ დისტრიბუტორის მფლობელს შეუძლია პარამეტრის მართვა.")
    supplier_id = _require_distributor_owner(user)
    supplier = await db.users.find_one(
        {"id": supplier_id, "role": "supplier"},
        {"_id": 0, "minimum_order_enabled": 1, "minimum_order_amount": 1},
    )
    if supplier is None:
        raise HTTPException(404, "დისტრიბუტორი ვერ მოიძებნა.")
    before = {"enabled": supplier.get("minimum_order_enabled", False), "amount": supplier.get("minimum_order_amount")}
    after = {"enabled": body.enabled, "amount": str(body.amount) if body.amount is not None else None}
    if before != after:
        query = {"id": supplier_id, "role": "supplier"}
        for field in ("minimum_order_enabled", "minimum_order_amount"):
            query[field] = supplier[field] if field in supplier else {"$exists": False}
        result = await db.users.update_one(query, {
            "$set": {"minimum_order_enabled": after["enabled"], "minimum_order_amount": after["amount"]},
            "$push": {"minimum_order_history": {
                "before": before, "after": after, "actor_id": user["id"], "at": now_iso(),
            }},
        })
        if result.matched_count != 1:
            raise HTTPException(409, "პარამეტრები შეიცვალა; განაახლეთ გვერდი და სცადეთ ხელახლა.")
    return after


@api.put("/profile")
async def update_profile(body: ProfileIn, user: dict = Depends(get_current_user)):
    upd = {k: v for k, v in body.model_dump().items() if v is not None}
    upd.pop("establishment_type", None)
    upd.pop("establishment_type_other", None)
    if "email" in upd:
        upd["email"] = upd["email"].lower()
        if upd["email"] != (user.get("email") or "").lower():
            if await db.users.find_one({"email": upd["email"], "id": {"$ne": user["id"]}}):
                raise HTTPException(409, "An account with this email already exists.")
            upd["email_verified"] = False
    if upd.get("city") is not None:
        upd["city"] = _canon_city(upd["city"])
    if "accountant_email" in upd:
        upd["accountant_email"] = upd["accountant_email"].strip().lower()
        if upd["accountant_email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", upd["accountant_email"]):
            raise HTTPException(422, "ბუღალტრის ელ.ფოსტა არასწორია")
    if "business_sectors" in upd:
        if user.get("role") != "supplier":
            upd.pop("business_sectors")
        else:
            upd["business_sectors"] = list(dict.fromkeys(str(s).strip() for s in upd["business_sectors"] if str(s).strip()))
            upd["servedSectors"] = upd["business_sectors"]
    if "identification_number" in upd:
        upd["identification_number"] = upd["identification_number"].strip()
        if not upd["identification_number"].isdigit() or len(upd["identification_number"]) not in (9, 11):
            raise HTTPException(422, "საიდენტიფიკაციო ან პირადი ნომერი უნდა შედგებოდეს ზუსტად 9 ან 11 ციფრისგან!")
    if "cities" in upd:
        upd["cities"] = _normalize_service_cities(upd["cities"], upd.get("city", user.get("city")))
    if "category_ids" in upd:
        if user.get("role") != "supplier":
            upd.pop("category_ids")
        else:
            upd["category_ids"], names = await _resolve_supplier_categories(upd["category_ids"])
            upd["category"] = ", ".join(names)
    if user.get("role") != "retailer":
        for k in ("card_name", "card_number", "card_expiry"):
            upd.pop(k, None)
    elif "card_number" in upd:
        num = upd.pop("card_number")
        if num:
            upd["card_last4"] = mask_card(num)
    if user.get("role") == "supplier":
        if "bank_name" in upd:
            upd["bank_name"] = _validate_bank_name(upd["bank_name"])
        if "bank_accounts" in upd:
            accounts, seen = [], set()
            for raw in upd["bank_accounts"][:10]:
                iban = _validate_iban(raw.get("iban"))
                if not iban or iban in seen:
                    continue
                seen.add(iban)
                previous = next((a for a in user.get("bank_accounts") or [] if a.get("iban") == iban), None)
                accounts.append({
                    "id": (previous or {}).get("id") or str(uuid.uuid4()),
                    "bank_name": _validate_bank_name(raw.get("bank_name")),
                    "iban": iban,
                    "bank_code": (raw.get("bank_code") or iban[4:6]).strip().upper()[:11],
                })
            upd["bank_accounts"] = accounts
            if accounts:
                upd["bank_name"], upd["iban"] = accounts[0]["bank_name"], accounts[0]["iban"]
    else:
        upd.pop("bank_accounts", None)
        if "bank_name" in upd:
            upd["bank_name"] = _validate_bank_name(upd["bank_name"])
    if user.get("role") == "supplier" and any(k in upd for k in ("bank_name", "iban", "bank_accounts")):
        before = {k: user.get(k) for k in ("bank_name", "iban", "bank_accounts")}
        after = {k: upd.get(k, user.get(k)) for k in before}
        if before != after:
            # Orders keep their own bank_account_snapshot; only the profile changes.
            await db.bank_account_history.insert_one({
                "id": str(uuid.uuid4()), "supplier_id": user["id"], "replaced": safeguards.redact(before),
                "replaced_by": safeguards.redact(after), "changed_at": now_iso(),
            })
            await log_financial_event("bank_details_changed", user, "supplier_bank", user["id"], before, after)
    try:
        await db.users.update_one({"id": user["id"]}, {"$set": _encrypt_sensitive_fields(upd)})
    except DuplicateKeyError as error:
        raise HTTPException(409, "An account with this email already exists.") from error
    if user.get("role") == "retailer" and user.get("store_access_role", "global_admin") == "global_admin":
        branch_updates = {
            key: upd[key] for key in ("address", "phone", "city") if key in upd
        }
        if branch_updates:
            branch_updates["updated_at"] = now_iso()
            location_changed = any(
                key in upd and upd[key] != user.get(key)
                for key in ("address", "city")
            )
            branch_update = {"$set": branch_updates}
            if location_changed:
                branch_update["$unset"] = {"lat": "", "lng": "", "route_coordinates": ""}
            await db.store_branches.update_one(
                {"retailer_id": store_owner_id(user), "is_default": True},
                branch_update,
            )
            if location_changed:
                await db.users.update_one(
                    {"id": user["id"]}, {"$unset": {"lat": "", "lng": "", "route_coordinates": ""}},
                )
    if user.get("role") == "supplier" and upd.get("business_name"):
        await db.products.update_many({"supplier_id": user["id"]}, {"$set": {"supplier_name": upd["business_name"]}})
    updated_user = await db.users.find_one({"id": user["id"]}, {"_id": 0, "password_hash": 0})
    await record_account_activity(user["id"], "profile_updated", user["id"])
    return public_user_document(updated_user)


# ---------- business logo ----------
@api.post("/profile/logo")
async def upload_logo(file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    data = await file.read(2 * 1024 * 1024 + 1)
    try:
        png = process_upload(data)
        await asyncio.to_thread(save_logo, user["id"], png)
    except LogoError as e:
        raise HTTPException(400, str(e))
    version = int(time.time())
    await db.users.update_one({"id": user["id"]}, {"$set": {"logo_url": f"/logos/{user['id']}?v={version}"}})
    return public_user_document(await db.users.find_one({"id": user["id"]}, {"_id": 0}))


@api.delete("/profile/logo")
async def remove_logo(user: dict = Depends(get_current_user)):
    await asyncio.to_thread(delete_logo, user["id"])
    await db.users.update_one({"id": user["id"]}, {"$unset": {"logo_url": ""}})
    return public_user_document(await db.users.find_one({"id": user["id"]}, {"_id": 0}))


@api.get("/logos/{user_id}")
@api.get("/profile/logo/{user_id}")
async def get_logo(user_id: str):
    # Public on purpose: <img> tags cannot send the Bearer header, and logos are not sensitive.
    owner = await db.users.find_one({"id": user_id}, {"_id": 0, "business_name": 1, "name": 1})
    name = (owner or {}).get("business_name") or (owner or {}).get("name") or ""
    png = await asyncio.to_thread(logo_bytes, user_id, name)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})


# ---------- product & category images ----------
@api.get("/product-images/{name}")
async def get_product_image(name: str):
    path = product_images.local_image_path(name)
    if not path or not path.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(path, media_type="image/jpeg", headers={
        "Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
    })


@api.get("/categories/images")
async def category_images():
    rows = await db.categories.find({}, {"_id": 0, "name": 1, "image": 1}).to_list(500)
    return {row["name"]: row["image"] for row in rows if row.get("image") and row.get("name")}


_IMAGE_ADMIN_FILTERS = {
    "missing": {"$or": [{"image": {"$in": product_images.MISSING_VALUES}}, {"image": {"$regex": r"^\s*$"}}]},
    "failed": {"image_status": {"$in": ["failed", "no_match"]}},
    "auto": {"image_source": "auto"},
    "manual": {"image_source": "manual"},
}


@api.get("/admin/product-images")
async def admin_list_product_images(
    status: str = "missing", limit: int = 50, offset: int = 0,
    user: dict = Depends(require_role("admin")),
):
    query = _IMAGE_ADMIN_FILTERS.get(status, {})
    size, skip = _page(limit, offset, 50)
    rows = await db.products.find(query, {
        "_id": 0, "id": 1, "name": 1, "category": 1, "supplier_name": 1, "image": 1, "image_source": 1,
        "image_status": 1, "image_confidence": 1, "image_match_level": 1, "image_attempts": 1,
    }).skip(skip).limit(size).to_list(size)
    for row in rows:
        if str(row.get("image", "")).startswith("data:"):
            row["image"] = ""  # keep list responses small; the product page shows the stored image
            row["image_inline"] = True
    counts = {key: await db.products.count_documents(value) for key, value in _IMAGE_ADMIN_FILTERS.items()}
    return {"items": rows, "counts": counts, "search_configured": product_images.search_enabled()}


@api.post("/admin/product-images/run")
async def admin_run_image_backfill(user: dict = Depends(require_role("admin"))):
    if not product_images.search_enabled():
        raise HTTPException(409, "PIXABAY_API_KEY is not configured on the server.")
    await product_images.check_existing_images(db, 20)
    return await product_images.process_pending_images(db, 20)


@api.post("/admin/product-images/{pid}/retry")
async def admin_retry_product_image(pid: str, replace: bool = False, user: dict = Depends(require_role("admin"))):
    product = await db.products.find_one({"id": pid}, {"_id": 0, "image_source": 1, "image_photo_key": 1, "image": 1})
    if not product:
        raise HTTPException(404, "Product not found")
    if product.get("image_source") == "manual" and not replace:
        raise HTTPException(409, "This product has a manually uploaded image. Upload a new one or confirm replacement.")
    update = {"$set": {"image_status": "pending", "image_attempts": 0, "image_source": None},
              "$unset": {"image_next_attempt_at": ""}}
    if product.get("image_photo_key"):
        update["$addToSet"] = {"image_excluded": product["image_photo_key"]}
    if replace or product_images.is_missing_media(product.get("image")):
        update["$set"]["image"] = ""
    await db.products.update_one({"id": pid}, update)
    product_images.schedule(db, [pid])
    return {"ok": True, "status": "pending", "search_configured": product_images.search_enabled()}


@api.post("/admin/product-images/{pid}/upload")
async def admin_upload_product_image(
    pid: str, file: UploadFile = File(...), user: dict = Depends(require_role("admin")),
):
    if not await db.products.find_one({"id": pid}, {"_id": 1}):
        raise HTTPException(404, "Product not found")
    data = await file.read(product_images.MAX_BYTES + 1)
    try:
        url = await product_images.store_image(await asyncio.to_thread(product_images.process_image, data))
    except product_images.ImageError as error:
        raise HTTPException(400, str(error))
    await db.products.update_one({"id": pid}, {"$set": {
        "image": url, "image_source": "manual", "image_status": "ok", "image_updated_at": now_iso(),
        "image_checked_at": now_iso(),
    }})
    return {"ok": True, "image": url}


# ---------- platform settings (service fee) ----------
@api.get("/settings")
async def read_settings(user: dict = Depends(get_current_user)):
    settings = public_settings(await get_settings())
    if user.get("role") != "admin":
        for field in ("fee_type", "fee_value", "fee_payer", "fee_history", "fee_rate_source"):
            settings.pop(field, None)
    return settings


@api.get("/admin/settings")
async def read_admin_settings(user: dict = Depends(require_role("admin"))):
    return public_settings(await get_settings(), include_sensitive=True)

@api.put("/admin/settings")
async def write_settings(body: SettingsIn, user: dict = Depends(require_role("admin"))):
    if body.fee_type != "percent":
        raise HTTPException(400, "Commission must be configured as a percentage.")
    if body.fee_payer != "supplier":
        raise HTTPException(400, "Commission is charged to distributors only.")
    if body.payment_provider is not None and body.payment_provider not in ("tbc", "bog", "stripe"):
        raise HTTPException(400, "Invalid payment provider")
    issuer_fields = (body.issuer_name, body.issuer_tax_id, body.issuer_iban)
    issuer_changed = any(value is not None for value in issuer_fields)
    issuer_confirmed = False
    if issuer_changed and all(value is not None for value in issuer_fields):
        if not body.issuer_name.strip() or not body.issuer_tax_id.strip():
            raise HTTPException(422, "Issuer name and tax ID are required.")
        body.issuer_iban = _validate_iban(body.issuer_iban)
        body.issuer_name = body.issuer_name.strip()
        body.issuer_tax_id = body.issuer_tax_id.strip()
        issuer_confirmed = True
    try:
        async with activity_transaction() as session:
            current = await db.settings.find_one({"id": "platform"}, {"_id": 0}, session=session) or {}
            current_rate = current.get("fee_value", PLATFORM_FEE_PERCENT)
            if current.get("fee_type") != "percent":
                current_rate = PLATFORM_FEE_PERCENT
            new_rate = moneylib.as_json(moneylib.q(body.fee_value if body.fee_value is not None else current_rate))
            history = list(current.get("fee_history") or [])
            rate_source = current.get("fee_rate_source") or "default"
            if body.fee_value is not None and (rate_source != "admin" or moneylib.q(current_rate) != moneylib.q(new_rate)):
                history.append({
                    "previous_rate": moneylib.as_json(moneylib.q(current_rate)),
                    "rate": new_rate, "changed_at": now_iso(),
                    "changed_by": user.get("id", ""), "changed_by_name": user.get("name", ""),
                })
                rate_source = "admin"
            upd = {
                "fee_type": "percent", "fee_value": new_rate, "fee_payer": "supplier",
                "fee_rate_source": rate_source, "fee_history": history[-100:],
            }
            if issuer_changed:
                upd["issuer_confirmed"] = issuer_confirmed
            for k in ("issuer_name", "issuer_tax_id", "issuer_iban",
                      "billing_overdue_limit", "billing_overdue_days", "billing_reminder_days",
                      "payment_provider"):
                v = getattr(body, k)
                if v is not None:
                    upd[k] = _encrypt_sensitive_fields({"issuer_iban": v})["issuer_iban"] if k == "issuer_iban" else v
            if body.payment_client_id is not None:
                upd["payment_client_id"] = body.payment_client_id.strip()
            if body.payment_secret and body.payment_secret.strip():
                upd["payment_secret_enc"] = encrypt_secret(body.payment_secret.strip())
            await db.settings.update_one({"id": "platform"}, {"$set": upd}, upsert=True, session=session)
            await db.admin_audit_logs.insert_one({
                "id": str(uuid.uuid4()), "actor_id": user["id"], "actor_role": user.get("role"),
                "action": "platform_settings_updated",
                "changed_fields": sorted(k for k in upd if k != "fee_history" and current.get(k) != upd[k]),
                "created_at": now_iso(),
            }, session=session)
            await record_account_activity(user["id"], "platform_settings_updated", user["id"], session=session)
    except PyMongoError as error:
        logger.exception("Could not commit platform settings and audit")
        raise HTTPException(503, "Settings update could not be confirmed; refresh and check the audit log.") from error
    return public_settings(await get_settings(), include_sensitive=True)


# ---------- categories ----------
DEFAULT_CATEGORY_NAMES = ["Beverages", "Groceries", "Snacks & Sweets", "Dry Goods", "Household Chemicals", "Packaging", "Hygiene", "Pet Supplies"]
_ALL_STD = set(DEFAULT_CATEGORY_NAMES)
# Which standard categories each establishment type buys. Unlisted types see everything.
ESTABLISHMENT_CATEGORIES = {
    "grocery": _ALL_STD - {"Pet Supplies"},
    "zoo": {"Pet Supplies", "Household Chemicals"},
    "pet_shop": {"Pet Supplies", "Household Chemicals"},
    "household": {"Household Chemicals", "Hygiene", "Packaging"},
    "restaurant_cafe_bar": {"Beverages", "Groceries", "Dry Goods", "Household Chemicals", "Hygiene", "Packaging"},
    "hotel_hostel": {"Household Chemicals", "Hygiene", "Packaging", "Beverages", "Dry Goods"},
    "laundry": {"Household Chemicals", "Hygiene", "Packaging"},
    "office_company": {"Household Chemicals", "Hygiene", "Packaging", "Beverages", "Dry Goods"},
    "carwash": {"Household Chemicals", "Packaging", "Hygiene"},
    "pharmacy": {"Hygiene", "Packaging", "Household Chemicals"},
    "horeca": _ALL_STD - {"Pet Supplies"},
}


def _category_allowed(name: str, allowed: Optional[set]) -> bool:
    # Custom categories outside the standard list are never restricted.
    return allowed is None or name in allowed or name not in _ALL_STD


async def _allowed_categories_for_user(user: Optional[dict]) -> Optional[set]:
    if not user or user.get("role") != "retailer":
        return None
    est = user.get("entityType") or user.get("entity_type") or user.get("businessType") or user.get("business_type") or user.get("establishment_type")
    if not est and store_owner_id(user) != user["id"]:
        owner = await db.users.find_one(
            {"id": store_owner_id(user)},
            {"_id": 0, "entityType": 1, "entity_type": 1, "businessType": 1, "business_type": 1, "establishment_type": 1},
        )
        est = (owner or {}).get("entityType") or (owner or {}).get("entity_type") or (owner or {}).get("businessType") or (owner or {}).get("business_type") or (owner or {}).get("establishment_type")
    sector = _normalize_business_sector(est)
    return ESTABLISHMENT_CATEGORIES.get(sector)


def _normalize_business_sector(value: Optional[str]) -> str:
    sector = str(value or "").strip().lower()
    aliases = {
        "სასურსათო მაღაზია": "grocery",
        "ზოო მაღაზია": "pet_shop",
        "zoo": "pet_shop",
        "საყოფაცხოვრებო საქონლის მაღაზია": "household",
        "რესტორანი / კაფე / ბარი": "restaurant_cafe_bar",
        "სასტუმრო / ჰოსტელი": "hotel_hostel",
        "სამრეცხაო": "laundry",
        "ოფისი / კომპანია": "office_company",
    }
    return aliases.get(sector, re.sub(r"[\s/-]+", "_", sector))


def _entity_group_for_type(value: Optional[str]) -> str:
    return "RETAIL" if _normalize_business_sector(value) in {"grocery", "pet_shop", "household"} else "SERVICE"


async def _entity_type_for_user(user: Optional[dict]) -> Optional[str]:
    if not user or user.get("role") != "retailer":
        return None
    entity_type = user.get("entityType") or user.get("entity_type") or user.get("businessType") or user.get("business_type") or user.get("establishment_type")
    if not entity_type and store_owner_id(user) != user["id"]:
        owner = await db.users.find_one(
            {"id": store_owner_id(user)},
            {"_id": 0, "entityType": 1, "entity_type": 1, "businessType": 1, "business_type": 1, "establishment_type": 1},
        )
        entity_type = (owner or {}).get("entityType") or (owner or {}).get("entity_type") or (owner or {}).get("businessType") or (owner or {}).get("business_type") or (owner or {}).get("establishment_type")
    return _normalize_business_sector(entity_type) or None


def _supplier_serves_entity(supplier: dict, entity_type: str) -> bool:
    sectors = supplier.get("servedSectors") or supplier.get("business_sectors") or []
    return any(_normalize_business_sector(sector) == entity_type for sector in sectors)


# Georgian labels map onto the canonical English names so the same category is never listed twice.
CATEGORY_ALIASES = {
    "პროდუქტები ცხოველებისთვის": "pet supplies", "ცხოველთა საკვები": "pet supplies", "ცხოველთა პროდუქცია": "pet supplies",
    "სასმელები": "beverages", "სურსათი": "groceries", "საკვები პროდუქტები": "groceries",
    "სნექები და ტკბილეული": "snacks & sweets", "სნეკები და ტკბილეული": "snacks & sweets",
    "მშრალი პროდუქტები": "dry goods", "მშრალი პროდუქტი": "dry goods",
    "საყოფაცხოვრებო ქიმია": "household chemicals", "შეფუთვა": "packaging", "ჰიგიენა": "hygiene",
}


async def _retailer_city(user: Optional[dict]) -> Optional[str]:
    if not user or user.get("role") != "retailer":
        return None
    city = _canon_city(user.get("city"))
    if not city and store_owner_id(user) != user["id"]:
        owner = await db.users.find_one({"id": store_owner_id(user)}, {"_id": 0, "city": 1})
        city = _canon_city((owner or {}).get("city"))
    return city or None


async def _serving_supplier_ids(entity_type: str, city: Optional[str] = None) -> List[str]:
    suppliers = await db.users.find(
        {"role": "supplier"}, {"_id": 0, "id": 1, "city": 1, "cities": 1, "business_sectors": 1, "servedSectors": 1},
    ).to_list(5000)
    return [s["id"] for s in suppliers
            if _supplier_serves_entity(s, entity_type) and _supplier_serves_city(s, city)]


@api.get("/categories")
async def list_categories(user: Optional[dict] = Depends(get_current_user)):
    allowed = await _allowed_categories_for_user(user)
    cats = await db.categories.find({}, {"_id": 0}).sort("name", 1).to_list(200)
    names = list(dict.fromkeys(c["name"] for c in cats if _category_allowed(c["name"], allowed)))
    entity_type = await _entity_type_for_user(user)
    if entity_type:
        serving_ids = await _serving_supplier_ids(entity_type, await _retailer_city(user))
        present = set(await db.products.distinct("category", {"supplier_id": {"$in": serving_ids}})) if serving_ids else set()
        names = [n for n in names if n in present]
    return names


@api.get("/categories/options")
async def list_category_options():
    cats = await db.categories.find({}, {"_id": 0, "id": 1, "name": 1}).sort("name", 1).to_list(200)
    seen, out = set(), []
    for c in cats:
        if not c.get("id") or not c.get("name"):
            continue
        key = CATEGORY_ALIASES.get(c["name"].strip().casefold(), c["name"].strip().casefold())
        if key in seen:
            continue
        seen.add(key)
        out.append({"id": c["id"], "name": c["name"]})
    return out


async def _resolve_supplier_categories(category_ids: List[str]) -> tuple:
    """Validate the selected Category ids; returns (unique ids, their names)."""
    ids = list(dict.fromkeys(str(i).strip() for i in (category_ids or []) if str(i).strip()))
    if not ids:
        return [], []
    found = await db.categories.find({"id": {"$in": ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(ids))
    by_id = {c["id"]: c["name"] for c in found}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        raise HTTPException(400, "არჩეული კატეგორია ვერ მოიძებნა.")
    return ids, [by_id[i] for i in ids]


async def _declared_category_names(supplier_ids: List[str]) -> dict:
    """supplier_id -> set of declared category names (suppliers with no selection are omitted)."""
    suppliers = await db.users.find(
        {"id": {"$in": supplier_ids}}, {"_id": 0, "id": 1, "category_ids": 1},
    ).to_list(len(supplier_ids) or 1)
    all_ids = {cid for s in suppliers for cid in s.get("category_ids") or []}
    if not all_ids:
        return {}
    cats = await db.categories.find({"id": {"$in": list(all_ids)}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(all_ids))
    names = {c["id"]: c["name"] for c in cats}
    return {
        s["id"]: {names[cid] for cid in s.get("category_ids") or [] if cid in names}
        for s in suppliers if any(cid in names for cid in s.get("category_ids") or [])
    }

@api.post("/categories")
async def add_category(body: CategoryIn, user: dict = Depends(get_current_user)):
    if user["role"] not in ("admin", "supplier"):
        raise HTTPException(403, "Not allowed")
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Name required")
    business_id = supplier_owner_id(user) if user.get("role") == "supplier" else None
    resolved = await _resolve_business_category_name(name, business_id=business_id)
    return await list_categories(user)


CATEGORY_MAP = {
    "სასმელები": ["სასმელები", "სასმელი", "წვენი", "წვენები", "წყალი", "წყლები", "კოკაკოლა", "კოკა-კოლა", "კოლა", "ფანტა", "სპრაით", "ლიმონადი", "ლუდი", "ღვინო", "juice", "water", "cola", "fanta", "sprite", "lemonade", "beer", "wine"],
    "ჰიგიენა": ["ჰიგიენა", "სალფეტკი", "სალფეტები", "საპონი", "საპნები", "შამპუნი", "შამპუნები", "ტუალეტი", "ტუალეტის", "ქაღალდი", "ტამპონი", "დეზოდორანტი", "soap", "shampoo", "napkin", "tissue", "toilet", "diaper", "toothpaste", "wipe"],
    "ნახევარფაბრიკატები": ["ნახევარფაბრიკატები", "ნახევარფაბრიკატი", "ხინკალი", "ხინკლები", "პელმენი", "პელმენები", "ვარენიკი", "ვარნიკი", "მანტი", "ნაგეტები", "ნაგეტი", "dumpling", "dumplings", "pelmeni", "khinkali", "nugget", "frozen"],
    "საყოფაცხოვრებო ქიმია": ["საყოფაცხოვრებო ქიმია", "სარეცხი", "ფხვნილი", "გამწმენდი", "ქლორი", "ბრილიანტი", "detergent", "bleach", "cleaner"],
    "სნექები და ტკბილეული": ["სნექები", "სნექი", "ტკბილეული", "ჩიფსი", "შოკოლადი", "კანფეტი", "ვაფლი", "ნამცხვარი", "snack", "chips", "chocolate", "candy", "cookie", "wafer"],
    "მშრალი პროდუქტები": ["მშრალი პროდუქტები", "ბრინჯი", "მაკარონი", "ფქვილი", "შაქარი", "მარილი", "ბურღულეული", "ზეთი", "რძე", "flour", "rice", "pasta", "sugar", "salt", "oil", "milk"],
    "სურსათი": ["სურსათი", "პური", "ყავა", "ხორცი", "თევზი", "კვერცხი", "კარაქი", "მაიონეზი", "კეტჩუპი", "ძეხვი", "იოგურტი", "ხაჭო", "bread", "cheese", "meat", "egg", "butter", "sausage"],
}


def _normalize_category_name(value: str) -> str:
    return " ".join(re.sub(r"[^\w\u10d0-\u10fa\u10fd\u10fc\u10fe\u10ff\u10f0-\u10f5\u10f6\u10f7\u10f8\u10f9A-Za-z0-9]+", " ", str(value or "")).split()).casefold()


CATEGORY_GROUP_LOOKUP = {}
for canonical, variants in CATEGORY_MAP.items():
    for variant in variants:
        CATEGORY_GROUP_LOOKUP[_normalize_category_name(variant)] = canonical
CATEGORY_GROUP_LOOKUP.update({
    "beverages": "სასმელები",
    "hygiene": "ჰიგიენა",
    "semi finished goods": "ნახევარფაბრიკატები",
    "semi_finished_goods": "ნახევარფაბრიკატები",
    "groceries": "სურსათი",
    "dry goods": "მშრალი პროდუქტები",
    "household chemicals": "საყოფაცხოვრებო ქიმია",
    "packaging": "შეფუთვა",
    "snacks sweets": "სნექები და ტკბილეული",
    "snacks & sweets": "სნექები და ტკბილეული",
    "pet supplies": "ცხოველთა საკვები",
})


def _category_group_name(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    clean = str(value).strip()
    if not clean:
        return None
    key = _normalize_category_name(clean)
    if not key or key in {"other", "სხვა", "others", "other products"}:
        return None
    if key in CATEGORY_GROUP_LOOKUP:
        return CATEGORY_GROUP_LOOKUP[key]
    return None


async def _resolve_business_category(
    raw_name: Optional[str], business_id: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    raw_name = (raw_name or "").strip() or "Other"
    canonical = (_category_group_name(raw_name) or classify_product_category(raw_name) or raw_name).strip()
    if not canonical or canonical in {"Other", "სხვა"}:
        canonical = canonical or "Other"
    category_collection = getattr(db, "categories", None)
    if business_id and category_collection is not None:
        variants = [str(v).strip() for v in CATEGORY_MAP.get(canonical, [canonical]) if str(v).strip()]
        variant_keys = {_normalize_category_name(v) for v in variants + [canonical] if v}
        existing = await category_collection.find({"business_id": business_id}, {"_id": 0, "id": 1, "name": 1}).to_list(500)
        match = next((
            c for c in existing
            if c.get("id") and _normalize_category_name(c.get("name", "")) in variant_keys
        ), None)
        if match:
            return str(match["name"]), match.get("id")
        doc = {"id": str(uuid.uuid4()), "name": canonical, "business_id": business_id}
        await category_collection.insert_one(doc)
        return canonical, doc["id"]
    return await ensure_category_name(canonical), None


async def _resolve_business_category_name(raw_name: Optional[str], business_id: Optional[str] = None) -> str:
    name, _ = await _resolve_business_category(raw_name, business_id)
    return name


# Product-name keyword rules run before CATEGORY_MAP synonym matching.
_SMART_CATEGORY_RULES = [
    ("ნახევარფაბრიკატები", ["ხინკალ", "პელმენ", "ვარენიკ", "ნაგეთს", "ნაგეტ", "მანტი", "დაქუცმაცებულ", "ნახევარფაბრ",
                            "dumpling", "pelmen", "khinkali", "nugget", "frozen"]),
    ("ჰიგიენა", ["სალფეტ", "საპონ", "შამპუნ", "კბილის", "პასტა კბილ", "ქაღალდ", "ტუალეტ", "პამპერს", "საფენ", "დეზოდორ",
                 "ხელსახოც", "ტამპონ", "საპარ", "soap", "shampoo", "napkin", "tissue", "toilet", "diaper", "toothpaste"]),
    ("საყოფაცხოვრებო ქიმია", ["სარეცხ", "ფხვნილ", "გამწმენდ", "ქლორ", "ჭურჭლის", "დეტერჯენტ", "ლაქის", "detergent", "bleach", "cleaner"]),
    ("სასმელები", ["კოკაკოლა", "კოკა-კოლა", "კოლა", "ფანტა", "სპრაით", "წვენ", "წყალი", "ლუდ", "ღვინ", "ლიმონად", "ენერგეტ",
                   "ბორჯომ", "ნაბეღლავ", "ჩაი", "ყავა", "სასმელ", "cola", "fanta", "sprite", "juice", "water", "beer", "wine",
                   "lemonade", "energy"]),
    ("ცხოველთა საკვები", ["ძაღლის", "კატის", "ცხოველ", "dog food", "cat food", "pet"]),
    ("სნექები და ტკბილეული", ["ჩიფს", "შოკოლად", "ნამცხვარ", "ორცხობილ", "კანფეტ", "ტკბილეულ", "ფისტაშ", "სნექ", "სნეკ", "ვაფლ",
                              "ტაფი", "ჟელე", "ნაყინ", "chips", "chocolate", "candy", "cookie", "snack", "wafer"]),
    ("შეფუთვა", ["პარკ", "ცელოფან", "ჭიქა", "კოლოფ", "ფოლგ", "ერთჯერად", "bag", "foil", "package"]),
    ("მშრალი პროდუქტები", ["ბრინჯ", "მაკარონ", "ფქვილ", "შაქარ", "მარილ", "ბურღულ", "ლობიო", "ცომ", "ზეთ", "რძე", "flour",
                           "sugar", "rice", "pasta", "salt", "oil"]),
    ("სურსათი", ["პური", "ყველ", "ხორც", "თევზ", "კვერცხ", "კარაქ", "მაიონეზ", "კეტჩუპ", "ძეხვ", "იოგურტ", "ხაჭო",
                 "bread", "cheese", "meat", "egg", "butter", "sausage"]),
]


def classify_product_category(name: str) -> Optional[str]:
    text = (name or "").casefold()
    if not text.strip():
        return None
    for category, stems in _SMART_CATEGORY_RULES:
        if any(stem in text for stem in stems):
            return category
    normalized_text = _normalize_category_name(text)
    for category, variants in CATEGORY_MAP.items():
        if any(
            _normalize_category_name(variant) in normalized_text
            for variant in variants
            if _normalize_category_name(variant)
        ):
            return category
    return None


async def ensure_category_name(name: str) -> str:
    """Return the stored name of the category, creating it if it does not exist yet."""
    name = name.strip()
    if getattr(db, "categories", None) is None:
        return name
    canonical = CATEGORY_ALIASES.get(name.casefold())
    candidates = [name]
    if canonical:
        english = next((n for n in DEFAULT_CATEGORY_NAMES if n.casefold() == canonical), None)
        candidates = [english, name] if english else [name]
    for candidate in candidates:
        found = await db.categories.find_one(
            {"name": {"$regex": f"^{re.escape(candidate)}$", "$options": "i"}}, {"_id": 0, "name": 1},
        )
        if found:
            return found["name"]
    await db.categories.insert_one({"id": str(uuid.uuid4()), "name": candidates[0]})
    return candidates[0]


async def smart_category_for(name: str, current: Optional[str], business_id: Optional[str] = None) -> str:
    """Prefer explicit category, otherwise resolve from the product name within the business scope."""
    category, _ = await smart_category_details_for(name, current, business_id)
    return category


async def resolve_product_category(
    name: str, business_id: Optional[str], current: Optional[str] = None,
) -> tuple[str, str]:
    """Shared resolver for manual create/edit and imports; always returns (category, category_id)."""
    category, category_id = await smart_category_details_for(name, current, business_id=business_id)
    if not category_id:
        raise HTTPException(500, "პროდუქტის კატეგორიის შენახვა ვერ მოხერხდა.")
    return category, category_id


async def smart_category_details_for(
    name: str, current: Optional[str], business_id: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Resolve the category label and, when business-scoped, its stored category id."""
    explicit = (current or "").strip()
    if explicit and explicit.casefold() not in ("other", "სხვა"):
        category_collection = getattr(db, "categories", None)
        if business_id and category_collection is not None:
            canonical = _category_group_name(explicit) or explicit
            variants = [str(value).strip() for value in CATEGORY_MAP.get(canonical, [canonical]) if str(value).strip()]
            variant_keys = {_normalize_category_name(value) for value in variants + [explicit] if value}
            existing = await category_collection.find(
                {"business_id": business_id}, {"_id": 0, "id": 1, "name": 1},
            ).to_list(500)
            match = next((
                item for item in existing
                if item.get("id") and _normalize_category_name(item.get("name", "")) in variant_keys
            ), None)
            if match:
                return str(match["name"]), match.get("id")
            category_id = str(uuid.uuid4())
            await category_collection.insert_one({
                "id": category_id, "name": canonical, "business_id": business_id,
            })
            return canonical, category_id
        return _category_group_name(explicit) or explicit, None
    detected = classify_product_category(name) or _category_group_name(name) or explicit or "Other"
    if business_id:
        return await _resolve_business_category(detected, business_id=business_id)
    return await ensure_category_name(detected), None

# ---------- commission billing & financials ----------
ISSUER_FIELDS = ("issuer_name", "issuer_tax_id", "issuer_iban")


def _month_bounds(year, month):
    # Month edges are midnight in platform time, expressed in UTC to match stored ISO timestamps.
    start = datetime(year, month, 1, tzinfo=moneylib.PLATFORM_TZ).astimezone(timezone.utc)
    nxt = (datetime(year + 1, 1, 1, tzinfo=moneylib.PLATFORM_TZ) if month == 12
           else datetime(year, month + 1, 1, tzinfo=moneylib.PLATFORM_TZ)).astimezone(timezone.utc)
    georgian_months = (
        "იანვარი", "თებერვალი", "მარტი", "აპრილი", "მაისი", "ივნისი",
        "ივლისი", "აგვისტო", "სექტემბერი", "ოქტომბერი", "ნოემბერი", "დეკემბერი",
    )
    return start, nxt, f"{georgian_months[month - 1]} {year}", f"{year:04d}-{month:02d}"


def _prev_month(dt):
    return (dt.year - 1, 12) if dt.month == 1 else (dt.year, dt.month - 1)


def _fmt(dt):
    georgian_months = (
        "იანვარი", "თებერვალი", "მარტი", "აპრილი", "მაისი", "ივნისი",
        "ივლისი", "აგვისტო", "სექტემბერი", "ოქტომბერი", "ნოემბერი", "დეკემბერი",
    )
    return f"{dt.day} {georgian_months[dt.month - 1]} {dt.year}"


async def _record_commission_credit(
    order: dict, amount, status: str, source_id: str, reason: str,
) -> Optional[dict]:
    amount = moneylib.q(amount)
    if amount <= 0:
        return None
    ledger = getattr(db, "commission_ledger", None)
    if ledger is None:
        raise HTTPException(503, "Commission ledger is unavailable; retry the accounting action.")
    transaction_id = f"credit:{source_id}"
    created_at = now_iso()
    transaction = {
        "id": transaction_id,
        "type": "credit",
        "status": status,
        "settlement_status": "pending",
        "supplier_id": order["supplier_id"],
        "order_id": order["id"],
        "order_no": order.get("order_no", ""),
        "source_id": source_id,
        "reason": reason,
        "amount": moneylib.as_json(amount),
        "remaining_amount": moneylib.as_json(amount),
        "currency": "GEL",
        "available_period": moneylib.to_platform_month(created_at),
        "created_at": created_at,
    }
    await ledger.update_one({"id": transaction_id}, {"$setOnInsert": transaction}, upsert=True)
    return await ledger.find_one({"id": transaction_id}, {"_id": 0})


async def _record_commission_accrual(order: dict, invoice_id: str, period: str, amount, session=None) -> None:
    amount = moneylib.q(amount)
    if amount <= 0:
        return
    ledger = getattr(db, "commission_ledger", None)
    if ledger is None:
        raise HTTPException(503, "Commission ledger is unavailable; retry invoice generation.")
    transaction = {
        "id": f"accrual:{order['id']}", "type": "accrual", "status": "Active",
        "settlement_status": "invoiced", "supplier_id": order["supplier_id"],
        "order_id": order["id"], "order_no": order.get("order_no", ""),
        "invoice_id": invoice_id, "period": period,
        "amount": moneylib.as_json(amount), "remaining_amount": 0.0,
        "currency": "GEL", "created_at": now_iso(),
    }
    result = await ledger.update_one({"id": transaction["id"]}, {"$setOnInsert": transaction},
                                     upsert=True, session=session)
    if result.upserted_id is None:
        raise HTTPException(409, "Commission has already been invoiced; refresh and retry.")


@asynccontextmanager
async def _billing_transaction():
    try:
        async with await client.start_session() as session:
            async with session.start_transaction():
                yield session
    except PyMongoError as error:
        message = str(error).lower()
        if getattr(error, "code", None) in (20, 303) and (
            "transaction numbers are only allowed" in message or "transactions are not supported" in message
        ):
            raise HTTPException(503, "Invoice generation requires a MongoDB replica set with transactions.") from error
        raise


def order_commission(o):
    return moneylib.as_json(moneylib.order_fee(o))


def effective_status(inv):
    if inv.get("status") == "paid":
        return "paid"
    try:
        due = datetime.fromisoformat(inv["due_date"])
    except Exception:
        return inv.get("status", "pending")
    return "overdue" if datetime.now(timezone.utc) > due else "pending"


def billing_should_freeze(invs: list, settings: dict) -> bool:
    """Block rule: with no thresholds set, any overdue invoice blocks; otherwise
    block when overdue balance exceeds the limit or the oldest overdue invoice
    is older than the allowed number of days."""
    now = datetime.now(timezone.utc)
    overdue = [i for i in invs if effective_status(i) == "overdue"]
    if not overdue:
        return False
    limit = moneylib.amount_or_zero(settings.get("billing_overdue_limit"))
    grace_days = int(settings.get("billing_overdue_days") or 0)
    if limit <= 0 and grace_days <= 0:
        return True
    if limit > 0 and moneylib.total_sum(i["amount"] for i in overdue) > limit:
        return True
    if grace_days > 0:
        for inv in overdue:
            try:
                days = (now - datetime.fromisoformat(inv["due_date"])).days
            except (KeyError, ValueError, TypeError):
                continue
            if days >= grace_days:
                return True
    return False


async def _notify_automatic_suspension(supplier_id, overdue, event):
    amount = moneylib.total_sum(
        max(moneylib.ZERO, moneylib.q(invoice.get("amount")) - moneylib.amount_or_zero(invoice.get("paid_amount")))
        for invoice in overdue
    )
    numbers = ", ".join(str(invoice.get("invoice_no") or invoice["id"]) for invoice in overdue)
    await notify(
        supplier_id,
        f"ვადაგადაცილებული ინვოისები: {numbers}. გადასახდელი თანხა: ₾{moneylib.as_json(amount):.2f}. "
        "თქვენი ანგარიში დროებით შეზღუდულია დავალიანების გამო.",
        "billing", notification_id=f"suspension-{event['id']}",
    )


async def recompute_freeze(supplier_id):
    for _ in range(20):
        supplier = await db.users.find_one({"id": supplier_id, "role": "supplier"}, {"_id": 0})
        if not supplier:
            raise HTTPException(404, "Distributor not found.")
        invoices = await db.invoices.find({"supplier_id": supplier_id}, {"_id": 0}).to_list(None)
        overdue = [invoice for invoice in invoices if effective_status(invoice) == "overdue"]
        current = supplier.get("status", "active")
        source = supplier.get("suspension_source")
        transition = None
        if overdue and current == "active":
            transition = "suspended"
        elif not overdue and current == "suspended" and source == "automatic":
            transition = "active"
        frozen = bool(overdue) or current == "suspended"
        update = {"billing_frozen": frozen}
        event = None
        if transition:
            now = now_iso()
            reason = "ვადაგადაცილებული საკომისიოს ინვოისი" if overdue else ""
            update.update({
                "status": transition, "active": transition == "active",
                "suspension_source": "automatic" if overdue else None,
                "status_reason": reason, "status_updated_at": now, "status_updated_by": "system",
                "billing_frozen": bool(overdue),
            })
            event = {
                "id": str(uuid.uuid4()), "previous_status": current, "status": transition,
                "reason": reason, "source": "automatic", "changed_at": now,
                "changed_by": "system", "changed_by_name": "System",
            }
        selector = {"id": supplier_id, "role": "supplier"}
        selector["suspension_revision"] = (
            supplier["suspension_revision"] if "suspension_revision" in supplier else {"$exists": False}
        )
        change = {"$set": update, "$inc": {"suspension_revision": 1}}
        if event:
            change["$push"] = {"account_status_history": event}
        result = await db.users.update_one(selector, change)
        if not result.matched_count:
            continue
        if event and overdue:
            await _notify_automatic_suspension(supplier_id, overdue, event)
        elif event:
            await notify(
                supplier_id, "ვადაგადაცილებული დავალიანება დაფარულია. შეკვეთების მიღება განახლდა.",
                "billing", notification_id=f"reactivation-{event['id']}",
            )
        elif source == "automatic" and overdue and current == "suspended":
            history = supplier.get("account_status_history") or []
            previous = next((entry for entry in reversed(history)
                             if entry.get("source") == "automatic" and entry.get("status") == "suspended"
                             and entry.get("id")), None)
            if previous:
                await _notify_automatic_suspension(supplier_id, overdue, previous)
        return update["billing_frozen"]
    raise HTTPException(409, "Distributor billing status changed concurrently; retry.")


def invoice_payment_link(invoice_id: str) -> str:
    base = (os.environ.get("INVOICE_PAYMENT_LINK_BASE", "").strip()
            or f"{os.environ.get('APP_BASE_URL', '').strip().rstrip('/')}/pay")
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}invoice_id={invoice_id}"


MAX_INVOICE_LINES = 500
MAX_INVOICE_SOURCE_BYTES = 8 * 1024 * 1024
MAX_INVOICE_LINE_BYTES = 1024 * 1024


def _check_invoice_lines(lines: list) -> None:
    if not isinstance(lines, list):
        raise HTTPException(503, "Invoice line items are invalid; contact support.")
    if len(lines) > MAX_INVOICE_LINES:
        raise HTTPException(413, f"Invoice exceeds the {MAX_INVOICE_LINES}-line rendering limit.")
    total_bytes = 0
    for line in lines:
        total_bytes += len(BSON.encode(line))
        if total_bytes > MAX_INVOICE_LINE_BYTES:
            raise HTTPException(413, "Invoice line details exceed the 1 MiB rendering limit.")


async def _invoice_with_line_items(invoice: dict) -> dict:
    if invoice.get("line_storage") != "separate":
        _check_invoice_lines(invoice.get("line_items", []))
        return invoice
    total = invoice.get("line_item_count")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise HTTPException(503, "Invoice line item count is invalid; contact support.")
    if total > MAX_INVOICE_LINES:
        raise HTTPException(413, f"Invoice exceeds the {MAX_INVOICE_LINES}-line rendering limit.")
    lines, total_bytes = [], 0
    cursor = db.invoice_line_items.find(
        {"invoice_id": invoice["id"]}, {"_id": 0, "invoice_id": 0, "position": 0},
    ).sort("position", 1).limit(MAX_INVOICE_LINES + 1).batch_size(20)
    async for line in cursor:
        total_bytes += len(BSON.encode(line))
        if len(lines) >= MAX_INVOICE_LINES or total_bytes > MAX_INVOICE_LINE_BYTES:
            raise HTTPException(413, "Invoice line details exceed the rendering limit.")
        lines.append(line)
    if len(lines) != total:
        raise HTTPException(503, "Invoice line items are incomplete; contact support.")
    return {**invoice, "line_items": lines}


async def _claim_invoice_email(invoice_id: str, kind: str) -> str:
    invoice = await db.invoices.find_one(
        {"id": invoice_id},
        {"_id": 0, "email_guard_version": 1, "invoice_email_status": 1, "due_soon_reminder_email_status": 1},
    )
    if invoice is None:
        raise HTTPException(404, "Invoice not found.")
    if invoice.get("email_guard_version") != 1:
        raise HTTPException(409, "Legacy invoice email history is unknown; check the email provider.")
    if kind == "invoice" and invoice.get("invoice_email_status") not in {"pending", "no_recipient"}:
        raise HTTPException(409, "Invoice email was sent or its delivery is uncertain; check the email provider.")
    if kind == "due_soon_reminder" and invoice.get("due_soon_reminder_email_status") in {
        "sent", "failed", "uncertain", "sending",
    }:
        raise HTTPException(409, "Invoice reminder was attempted; check the email provider.")
    event = f"{kind}:{invoice_id}"
    if kind in {"overdue_reminder", "manual_reminder"}:
        event += f":{datetime.now(timezone.utc).date().isoformat()}"
    event_id = hashlib.sha256(event.encode("utf-8")).hexdigest()
    try:
        await db.invoice_email_attempts.insert_one({
            "_id": event_id, "invoice_id": invoice_id, "kind": kind,
            "status": "sending", "created_at": now_iso(),
        })
    except DuplicateKeyError as error:
        raise HTTPException(
            409, "This email was already attempted; check the provider before taking further action.",
        ) from error
    return event_id


async def _send_invoice_email_notice(invoice_id: str, to: str, subject: str,
                                    html: str, kind: str, pdf_invoice: Optional[dict] = None) -> bool:
    attachments = None
    if pdf_invoice is not None:
        try:
            pdf = await asyncio.to_thread(build_invoice_pdf, pdf_invoice)
        except Exception:
            logger.exception("Could not render invoice PDF for email, invoice %s", invoice_id)
            raise HTTPException(503, "Invoice PDF could not be generated.")
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(pdf_invoice.get("invoice_no") or invoice_id))
        attachments = [{
            "filename": f"{safe_name}.pdf", "content": pdf, "content_type": "application/pdf",
        }]
    event_id = await _claim_invoice_email(invoice_id, kind)
    sent = await try_send_email(
        to=to, subject=subject, html=html, attachments=attachments,
        idempotency_key=f"invoice-email/{event_id}",
    )
    attempted_at = now_iso()
    await db.invoice_email_attempts.update_one({"_id": event_id}, {"$set": {
        "status": "sent" if sent else "uncertain", "completed_at": attempted_at,
    }})
    fields = {
        f"{kind}_email_status": "sent" if sent else "uncertain",
        f"{kind}_email_attempted_at": attempted_at,
    }
    if sent:
        fields[f"{kind}_email_sent_at"] = attempted_at
    await db.invoices.update_one({"id": invoice_id}, {"$set": fields})
    return sent


async def do_generate_invoices(period=None, supplier_id=None):
    settings = await get_settings()
    if not settings.get("issuer_confirmed") or any(not settings.get(k) for k in ISSUER_FIELDS):
        raise HTTPException(409, "Configure and confirm the invoice issuer details in admin settings first.")
    _validate_iban(settings["issuer_iban"])
    issuer = {k: settings[k] for k in ISSUER_FIELDS}
    now = datetime.now(timezone.utc)
    if supplier_id and period:
        raise HTTPException(400, "A supplier invoice cannot specify a billing month.")
    if supplier_id:
        platform_now = now.astimezone(moneylib.PLATFORM_TZ)
        y, m = platform_now.year, platform_now.month
    elif period:
        y, m = int(period[:4]), int(period[5:7])
    else:
        y, m = _prev_month(now.astimezone(moneylib.PLATFORM_TZ))
    start, nxt, label, period_str = _month_bounds(y, m)
    if supplier_id:
        label = "დაგროვილი შეკვეთები"
    issue_dt = now
    due_dt = issue_dt + timedelta(days=5)
    created = []
    supplier_query = {"role": "supplier"}
    if supplier_id:
        supplier_query["id"] = supplier_id
    suppliers = await db.users.find(supplier_query, {"_id": 0, "password_hash": 0}).to_list(None)
    if supplier_id and not suppliers:
        raise HTTPException(404, "Distributor not found.")
    already_invoiced = {
        i["supplier_id"] async for i in db.invoices.find(
            {"period": period_str, "generation_type": {"$ne": "manual"}}, {"_id": 0, "supplier_id": 1}
        )
    }
    for sup in suppliers:
        if not supplier_id and sup["id"] in already_invoiced:
            continue
        order_query = {"supplier_id": sup["id"], "status": "Delivered", "external_order": {"$ne": True}}
        if not supplier_id:
            order_query["delivered_at"] = {"$gte": start.isoformat(), "$lt": nxt.isoformat()}
        orders, source_bytes = [], 0
        async for order in db.orders.find(order_query, {"_id": 0}).batch_size(200):
            if not order.get("invoice_id") and not order.get("commission_settled") and moneylib.order_fee(order) > 0:
                source_bytes += len(BSON.encode(order))
                if len(orders) >= MAX_INVOICE_LINES or source_bytes > MAX_INVOICE_SOURCE_BYTES:
                    raise HTTPException(413, "Invoice exceeds the order count or 8 MiB source-data limit; contact support.")
                orders.append(order)
        if not orders:
            continue
        ledger = getattr(db, "commission_ledger", None)
        credits = []
        if ledger is not None:
            credit_cursor = ledger.find({
                "supplier_id": sup["id"], "type": "credit", "settlement_status": "pending",
                "available_period": {"$lte": period_str},
            }, {"_id": 0}).sort("created_at", 1).batch_size(20)
            async for credit in credit_cursor:
                source_bytes += len(BSON.encode(credit))
                if len(credits) >= MAX_INVOICE_LINES or source_bytes > MAX_INVOICE_SOURCE_BYTES:
                    raise HTTPException(413, "Invoice exceeds the credit count or 8 MiB source-data limit; contact support.")
                credits.append(credit)
        line_items, amount, sales, returned_sales = [], moneylib.ZERO, moneylib.ZERO, moneylib.ZERO
        for o in orders:
            c = moneylib.order_fee(o)
            order_total = moneylib.q(o.get("total"))
            net_total = moneylib.order_net_total(o)
            amount += c
            sales += order_total
            returned_sales += max(moneylib.ZERO, order_total - net_total)
            line_items.append({"order_no": o["order_no"], "date": (o.get("delivered_at") or "")[:10],
                               "payment_method": o.get("payment_method", "cash"),
                               "order_total": moneylib.as_json(order_total),
                               "returned_amount": moneylib.as_json(max(moneylib.ZERO, order_total - net_total)),
                               "commissionable_sales": moneylib.as_json(net_total),
                               "commission_rate": o.get("commission_rate", o.get("fee_value", PLATFORM_FEE_PERCENT)),
                               "commission": moneylib.as_json(c),
                               "status": "Active"})
        accrued_amount = amount
        credit_balance = moneylib.total_sum(
            credit.get("remaining_amount", credit.get("amount", 0)) for credit in credits
        )
        applied_credit = min(accrued_amount, credit_balance)
        credit_to_apply = applied_credit
        applied_credit_rows = []
        for credit in credits:
            if credit_to_apply <= 0:
                break
            remaining_credit = moneylib.q(credit.get("remaining_amount", credit.get("amount", 0)))
            credit_amount = min(remaining_credit, credit_to_apply)
            if credit_amount <= 0:
                continue
            line_items.append({
                "type": "credit_note", "order_no": credit.get("order_no", ""),
                "date": str(credit.get("created_at", ""))[:10], "order_total": 0.0,
                "commission": moneylib.as_json(-credit_amount), "status": credit.get("status"),
                "credit_note_id": credit["id"], "description": credit.get("reason", ""),
            })
            applied_credit_rows.append((credit, credit_amount, remaining_credit - credit_amount))
            credit_to_apply -= credit_amount
        _check_invoice_lines(line_items)
        amount = max(moneylib.ZERO, accrued_amount - applied_credit)
        iid = str(uuid.uuid4())
        inv = {"id": iid, "invoice_no": f"INV-{period_str.replace('-', '')}-{iid.replace('-', '').upper()}",
               "generation_type": "manual" if supplier_id else "monthly",
               "supplier_id": sup["id"], "supplier_name": sup.get("business_name", ""),
               "supplier_tax_id": sup.get("identification_number", ""), "supplier_email": sup.get("email", ""),
               "period": period_str, "period_label": label,
               "line_items": line_items, "order_count": len(orders),
               "line_storage": "separate", "line_item_count": len(line_items),
               "total_sales": moneylib.as_json(sales), "returned_sales": moneylib.as_json(returned_sales),
               "commissionable_sales": moneylib.as_json(sales - returned_sales),
               "gross_commission": moneylib.as_json(accrued_amount),
               "credit_adjustment": moneylib.as_json(applied_credit), "amount": moneylib.as_json(amount), "currency": "GEL",
               "credit_adjustment_ids": [credit["id"] for credit, _, _ in applied_credit_rows],
               "status": "paid" if amount == 0 else "pending",
               "paid_via": "commission_credit" if amount == 0 else None,
               "paid_at": issue_dt.isoformat() if amount == 0 else None,
               "issue_date": issue_dt.isoformat(), "issue_label": _fmt(issue_dt),
               "payment_link": invoice_payment_link(iid), "payment_reference": iid,
               "payment_reference_normalized": iid.casefold(),
               "due_date": due_dt.isoformat(), "due_label": _fmt(due_dt),
               "email_guard_version": 1,
               "invoice_email_status": "pending" if sup.get("email") else "no_recipient",
               **issuer, "created_at": now_iso()}
        async with _billing_transaction() as session:
            for order in orders:
                order_filter = {
                    "id": order["id"], "supplier_id": sup["id"], "status": "Delivered",
                    "external_order": {"$ne": True}, "invoice_id": {"$in": [None, ""]},
                    "commission_settled": {"$ne": True},
                    "updated_at": order["updated_at"] if "updated_at" in order else {"$exists": False},
                }
                result = await db.orders.update_one(order_filter, {"$set": {"invoice_id": iid}}, session=session)
                if result.modified_count != 1:
                    raise HTTPException(409, "An order changed or was invoiced concurrently; refresh and retry.")
                await _record_commission_accrual(order, iid, period_str, moneylib.order_fee(order), session=session)
            for credit, credit_amount, remaining_credit in applied_credit_rows:
                credit_filter = {"id": credit["id"], "settlement_status": "pending",
                                 "remaining_amount": credit["remaining_amount"] if "remaining_amount" in credit else {"$exists": False}}
                result = await ledger.update_one(credit_filter, {"$set": {
                    "remaining_amount": moneylib.as_json(remaining_credit),
                    "settlement_status": "applied" if remaining_credit <= 0 else "pending",
                    "applied_invoice_id": iid,
                    "applied_amount": moneylib.as_json(credit_amount),
                    "updated_at": now_iso(),
                }}, session=session)
                if result.modified_count != 1:
                    raise HTTPException(409, "A commission credit changed; refresh and retry.")
            for start_index in range(0, len(line_items), 200):
                await db.invoice_line_items.insert_many([
                    {"invoice_id": iid, "position": position, **line_items[position]}
                    for position in range(start_index, min(start_index + 200, len(line_items)))
                ], session=session)
            invoice_document = {key: value for key, value in inv.items() if key != "line_items"}
            await db.invoices.insert_one(_encrypt_sensitive_fields(invoice_document), session=session)
        await notify(
            sup["id"],
            f"გამოიწერა საკომისიოს ახალი ინვოისი №{inv['invoice_no']} ({label}) — "
            f"₾{inv['amount']:.2f}; გადახდის ვადა: {inv['due_label']}.",
            "billing", invoice_id=iid, notification_id=f"invoice-issued-{iid}",
        )
        if sup.get("email"):
            await _gather_limited([_send_invoice_email_notice(
                iid, sup["email"], f"Your Distro Logistics commission invoice {inv['invoice_no']}",
                invoice_email_html(inv), "invoice", pdf_invoice=inv,
            )])
        created.append(inv["invoice_no"])
    return created


async def _gather_limited(coroutines, limit: int = 10):
    """Run coroutines concurrently with a cap; one failure never blocks the rest."""
    semaphore = asyncio.Semaphore(limit)

    async def run(coro):
        async with semaphore:
            try:
                return await coro
            except Exception:
                logger.exception("Background job failed")
    return await asyncio.gather(*(run(c) for c in coroutines))


async def do_billing_check():
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    await check_distributor_suspensions()
    settings = await get_settings()
    lead_days = int(settings.get("billing_reminder_days") or 2)
    invs = await db.invoices.find({"status": {"$ne": "paid"}}, {"_id": 0}).to_list(2000)
    reminded = []
    for inv in invs:
        status = effective_status(inv)
        if status not in {"pending", "overdue"}:
            continue
        sup = None
        if not inv.get("payment_method_reminder_sent"):
            sup = await db.users.find_one({"id": inv["supplier_id"]}, {"_id": 0})
            if sup:
                await notify(
                    inv["supplier_id"],
                    f"ინვოისი №{inv['invoice_no']} გადასახდელია. გახსენით ინვოისი და აირჩიეთ ხელმისაწვდომი "
                    "ბანკის checkout ან გამოიყენეთ ინვოისში მოცემული გადარიცხვის ინსტრუქცია. "
                    "გადახდა უნდა დაიწყოთ და დაადასტუროთ თავად.",
                    "billing", invoice_id=inv["id"],
                    notification_id=f"invoice-payment-method-reminder-{inv['id']}",
                )
                await db.invoices.update_one({"id": inv["id"]}, {"$set": {"payment_method_reminder_sent": True}})
        if status == "overdue":
            if inv.get("reminded_on") == today:
                continue
            if sup is None:
                sup = await db.users.find_one({"id": inv["supplier_id"]}, {"_id": 0})
            email_status = "no_recipient"
            if sup and sup.get("email"):
                email_invoice = _decrypt_sensitive_fields(inv)
                try:
                    email_sent = await _send_invoice_email_notice(
                        inv["id"], sup["email"], f"Overdue: commission invoice {inv['invoice_no']}",
                        reminder_email_html(email_invoice), "overdue_reminder",
                    )
                except HTTPException as error:
                    if error.status_code != 409:
                        raise
                    logger.warning("Invoice reminder already attempted; check provider: %s", inv["id"])
                    continue
                email_status = "sent" if email_sent else "uncertain"
            await notify(
                inv["supplier_id"],
                f"ინვოისი №{inv['invoice_no']} ვადაგადაცილებულია. გადახდამდე ახალი შეკვეთების მიღება შეიძლება შეჩერდეს.",
                "billing", invoice_id=inv["id"],
            )
            await db.invoices.update_one({"id": inv["id"]}, {"$set": {
                "reminded_on": today,
                "overdue_reminder_email_status": email_status,
            }})
            reminded.append(inv["invoice_no"])
        elif status == "pending" and not inv.get("due_soon_reminded"):
            try:
                due = datetime.fromisoformat(inv["due_date"])
            except (KeyError, ValueError, TypeError):
                continue
            if due - now > timedelta(days=lead_days):
                continue
            if sup is None:
                sup = await db.users.find_one({"id": inv["supplier_id"]}, {"_id": 0})
            email_status = "no_recipient"
            if sup and sup.get("email"):
                try:
                    email_invoice = await _invoice_with_line_items(_decrypt_sensitive_fields(inv))
                    email_sent = await _send_invoice_email_notice(
                        inv["id"], sup["email"], f"Payment due soon: invoice {inv['invoice_no']}",
                        invoice_email_html(email_invoice), "due_soon_reminder",
                    )
                except HTTPException as error:
                    if error.status_code == 413:
                        logger.error("Invoice reminder exceeds rendering limits: %s", inv["id"])
                        continue
                    if error.status_code != 409:
                        raise
                    logger.warning("Invoice reminder already attempted; check provider: %s", inv["id"])
                    continue
                email_status = "sent" if email_sent else "uncertain"
            await notify(
                inv["supplier_id"],
                f"ინვოისის №{inv['invoice_no']} გადახდის ვადა უახლოვდება: {inv['due_label']} (₾{inv['amount']:.2f}).",
                "billing", invoice_id=inv["id"],
            )
            await db.invoices.update_one({"id": inv["id"]}, {"$set": {
                "due_soon_reminded": True,
                "due_soon_reminder_email_status": email_status,
            }})
            reminded.append(inv["invoice_no"])
    return reminded


async def check_distributor_suspensions():
    async for supplier in db.users.find({"role": "supplier"}, {"_id": 0, "id": 1}):
        try:
            await recompute_freeze(supplier["id"])
        except (HTTPException, PyMongoError, TypeError, ValueError):
            logger.exception("Could not reconcile distributor suspension for %s", supplier["id"])


async def suspension_scheduler_loop():
    while True:
        try:
            await check_distributor_suspensions()
        except asyncio.CancelledError:
            raise
        except PyMongoError:
            logger.exception("Distributor suspension check failed")
        await asyncio.sleep(60)


async def billing_scheduler_loop():
    """Daily in-process scheduler: invoices on the 1st of the month, reminders and blocking every day."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            if now.day == 1:
                try:
                    await do_generate_invoices()
                except Exception:
                    logger.exception("Scheduled invoice generation failed")
            await do_billing_check()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled billing run failed")
        await asyncio.sleep(6 * 3600)


@api.get("/invoices")
async def list_invoices(
    response: Response, status: Optional[str] = None, supplier_id: Optional[str] = None,
    limit: Optional[int] = None, offset: int = 0, user: dict = Depends(get_current_user),
):
    if user["role"] == "supplier":
        if user.get("supplier_access_role") == "branch_manager":
            raise HTTPException(403, "Platform commission invoices are available to distributor owners only.")
        q = {"supplier_id": supplier_owner_id(user)}
    elif user["role"] == "admin":
        q = {"supplier_id": supplier_id} if supplier_id else {}
    else:
        raise HTTPException(403, "Not allowed")
    now_iso_value = datetime.now(timezone.utc).isoformat()
    if status == "paid":
        q["status"] = "paid"
    elif status == "unpaid":
        q["status"] = {"$ne": "paid"}
    elif status == "overdue":
        q.update({"status": {"$ne": "paid"}, "due_date": {"$lt": now_iso_value}})
    elif status == "pending":
        q.update({"status": {"$ne": "paid"}, "due_date": {"$gte": now_iso_value}})
    size, skip = _page(limit, offset, 2000)
    response.headers["X-Total-Count"] = str(await db.invoices.count_documents(q))
    invs = await db.invoices.find(q, {"_id": 0, "line_items": 0}).sort("created_at", -1).skip(skip).limit(size).to_list(size)
    for i in invs:
        i.update(_decrypt_sensitive_fields(i))
        i["effective_status"] = effective_status(i)
        i.setdefault("payment_link", invoice_payment_link(i["id"]))
    return invs


@api.get("/supplier/billing/summary")
async def supplier_billing_summary(user: dict = Depends(require_role("supplier"))):
    if user.get("supplier_access_role") == "branch_manager":
        raise HTTPException(403, "Platform commission billing is available to distributor owners only.")
    supplier_id = supplier_owner_id(user)
    now = datetime.now(timezone.utc).astimezone(moneylib.PLATFORM_TZ)
    start, nxt, label, _period = _month_bounds(now.year, now.month)
    orders = db.orders.find({
        "supplier_id": supplier_id, "status": "Delivered", "external_order": {"$ne": True},
        "delivered_at": {"$gte": start.isoformat(), "$lt": nxt.isoformat()},
    }, {"_id": 0, "total": 1, "commission_amount": 1, "service_fee": 1,
        "commission_rate": 1, "fee_value": 1, "source": 1, "commission_status": 1,
        "invoice_id": 1, "commission_settled": 1, "items": 1})
    current_period_sales = accrued = moneylib.ZERO
    async for order in orders:
        current_period_sales += moneylib.order_net_total(order)
        if not order.get("invoice_id") and not order.get("commission_settled"):
            accrued += moneylib.order_fee(order)
    outstanding = collected = moneylib.ZERO
    unpaid_count = paid_count = 0
    invoices = db.invoices.find({"supplier_id": supplier_id}, {"_id": 0, "amount": 1, "status": 1})
    async for invoice in invoices:
        amount = moneylib.q(invoice.get("amount", 0))
        if invoice.get("status") == "paid":
            collected += amount
            paid_count += 1
        else:
            outstanding += amount
            unpaid_count += 1
    return {
        "period_label": label,
        "current_period_sales": moneylib.as_json(current_period_sales),
        "accrued_commission": moneylib.as_json(accrued),
        "unpaid_invoice_total": moneylib.as_json(outstanding),
        "payable_total": moneylib.as_json(outstanding + accrued),
        "paid_commission_total": moneylib.as_json(collected),
        "unpaid_invoice_count": unpaid_count, "paid_invoice_count": paid_count,
    }


async def settle_invoice_payment(
    inv: dict, amount: Optional[float], reference: str,
    transaction_id: Optional[str] = None, currency: Optional[str] = None,
    paid_via: str = "bank_webhook", extra_fields: Optional[dict] = None,
    expected_invoice_payment: Optional[str] = None,
) -> dict:
    """Mark an invoice paid (idempotent); returns the stored invoice."""
    if inv.get("status") == "paid":
        return inv
    if amount is not None and moneylib.q(amount) < moneylib.q(inv.get("amount")):
        raise HTTPException(409, "Partial payment cannot settle the invoice.")
    fields = {
        "status": "paid", "paid_at": now_iso(), "paid_via": paid_via,
        "payment_reference": reference or inv.get("payment_reference", ""),
        "paid_amount": amount if amount is not None else inv.get("amount"),
    }
    if extra_fields:
        fields.update(extra_fields)
    if transaction_id:
        fields["bank_transaction_id"] = transaction_id
    if currency:
        fields["paid_currency"] = currency
    selector = {"id": inv["id"], "status": {"$ne": "paid"}}
    update = {"$set": fields, "$unset": {
        "invoice_payment_processing": "", "invoice_payment_id": "", "invoice_payment_started_at": "",
    }}
    if expected_invoice_payment:
        selector["invoice_payment_id"] = expected_invoice_payment
    result = await db.invoices.update_one(
        selector,
        update,
    )
    if result.modified_count:
        await recompute_freeze(inv["supplier_id"])
        await notify(
            inv["supplier_id"], f"ინვოისი №{inv['invoice_no']} წარმატებით გადახდილია. გმადლობთ!",
            "billing", invoice_id=inv["id"],
            notification_id=f"invoice-bank-{transaction_id}" if transaction_id else None,
        )
    return await db.invoices.find_one({"id": inv["id"]}, {"_id": 0})


class InvoicePaymentCheckoutIn(BaseModel):
    gateway: str = Field(pattern="^(tbc|bog)$")


@api.post("/invoices/{iid}/pay")
async def start_invoice_payment(
    iid: str,
    body: InvoicePaymentCheckoutIn,
    request: Request,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    user: dict = Depends(require_role("supplier")),
):
    return await _idempotent(
        f"invoice-payment:{iid}", user, idempotency_key, body.model_dump(mode="json"),
        lambda: _start_invoice_bank_checkout(iid, body.gateway, request, user),
    )

def enforce_webhook_ip(request: Request) -> None:
    client_info = getattr(request, "client", None)
    host = client_info.host if client_info else None
    allowlist = os.environ.get("WEBHOOK_ALLOWED_IPS", "").strip()
    if os.environ.get("APP_ENV", "").strip().lower() == "production" and not allowlist:
        raise HTTPException(503, "Webhook IP allowlist is not configured.")
    if not safeguards.ip_allowed(host, allowlist):
        logger.warning("Webhook rejected: source address not in WEBHOOK_ALLOWED_IPS")
        raise HTTPException(403, "Source address is not allowed.")


async def deduplicated_webhook(source: str, event_id, raw_body: bytes, handler):
    """Run handler once per provider event; returns None for a replay. The claim is released on failure so the provider can retry."""
    events = getattr(db, "webhook_events", None)
    key = safeguards.webhook_event_key(source, event_id, raw_body)
    if not await safeguards.claim_webhook_event(events, key):
        return None
    try:
        return await handler()
    except BaseException:
        await safeguards.release_webhook_event(events, key)
        raise


@api.post("/invoices/webhook")
async def invoice_payment_webhook(request: Request):
    enforce_webhook_ip(request)
    secret = os.environ.get("INVOICE_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(503, "Invoice webhook is not configured.")
    raw_body = await request.body()
    signature = request.headers.get("X-Signature", "").strip().removeprefix("sha256=")
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(signature, expected):
        raise HTTPException(401, "Invalid webhook signature.")
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "Invalid webhook payload.")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid webhook payload.")
    invoice_id = payload.get("invoice_id")
    if not isinstance(invoice_id, str) or not invoice_id:
        raise HTTPException(400, "invoice_id is required.")
    inv = await db.invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found.")
    if str(payload.get("status", "")).strip().lower() not in {"success", "succeeded", "paid", "completed"}:
        return {"ok": True, "invoice_id": invoice_id, "status": inv.get("status"), "updated": False}
    if payload.get("amount") is None:
        raise HTTPException(400, "A payment amount is required.")
    try:
        amount = moneylib.q(payload["amount"])
        invoice_amount = moneylib.q(inv.get("amount"))
    except moneylib.MoneyError:
        raise HTTPException(400, "Invalid amount.")
    currency = str(payload.get("currency") or "").strip().upper()
    invoice_currency = str(inv.get("currency") or "GEL").strip().upper()
    if currency != invoice_currency:
        raise HTTPException(409, "Payment currency does not match invoice currency.")
    if amount != invoice_amount:
        raise HTTPException(409, "Paid amount does not exactly match the invoice amount.")
    amount = moneylib.as_json(amount)

    async def settle():
        updated = await settle_invoice_payment(
            inv, amount, str(payload.get("reference") or payload.get("transaction_id") or ""),
            transaction_id=str(payload.get("transaction_id") or "") or None, currency=currency,
        )
        return {"ok": True, "invoice_id": invoice_id, "status": updated["status"],
                "updated": inv.get("status") != "paid"}

    event_id = payload.get("event_id") or payload.get("transaction_id")
    result = await deduplicated_webhook(f"invoice:{invoice_id}", event_id, raw_body, settle)
    if result is None:  # replay of an event that was already processed
        return {"ok": True, "invoice_id": invoice_id, "status": inv.get("status"), "updated": False, "duplicate": True}
    return result


@api.post("/v1/invoices/bank-webhook")
async def bank_invoice_payment_webhook(request: Request):
    enforce_webhook_ip(request)
    secret = os.environ.get("BANK_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Bank invoice webhook is not configured.")
    raw_body = await request.body()
    signature = request.headers.get("X-Signature", "").strip().removeprefix("sha256=")
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(signature, expected):
        raise HTTPException(401, "Invalid webhook signature.")
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "Invalid bank callback payload.")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid bank callback payload.")

    raw_transaction_id = payload.get("transaction_id") or payload.get("transactionId") or payload.get("id")
    if raw_transaction_id is None or isinstance(raw_transaction_id, bool):
        raise HTTPException(400, "transaction_id is required.")
    transaction_id = str(raw_transaction_id).strip()
    if not transaction_id or len(transaction_id) > 200:
        raise HTTPException(400, "Invalid transaction_id.")

    raw_reference = payload.get("reference") or payload.get("invoice_reference") or payload.get("description")
    if not isinstance(raw_reference, str) or not raw_reference.strip():
        raise HTTPException(400, "Invoice reference is required.")
    reference = raw_reference.strip()
    normalized_reference = reference.casefold()
    invoice = await db.invoices.find_one({"payment_reference_normalized": normalized_reference}, {"_id": 0})
    if not invoice:
        raise HTTPException(404, "Invoice not found for payment reference.")

    currency = str(payload.get("currency") or "").strip().upper()
    invoice_currency = str(invoice.get("currency") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency) or currency != invoice_currency:
        raise HTTPException(409, "Payment currency does not match invoice currency.")
    try:
        amount = moneylib.q(payload.get("amount"))
        invoice_amount = moneylib.q(invoice.get("amount"))
    except moneylib.MoneyError:
        raise HTTPException(400, "A valid payment amount is required.")
    if amount <= 0 or amount != invoice_amount:
        raise HTTPException(409, "Payment amount does not exactly match invoice amount.")

    provider_status = str(payload.get("status") or "").strip().casefold()
    if provider_status not in {"success", "succeeded", "paid", "completed"}:
        return {"ok": True, "invoice_id": invoice["id"], "status": invoice.get("status"), "updated": False}

    fingerprint_data = {
        "transaction_id": transaction_id, "reference": normalized_reference,
        "amount": str(amount), "currency": currency,
    }
    payload_hash = hashlib.sha256(json.dumps(fingerprint_data, sort_keys=True).encode("utf-8")).hexdigest()
    transactions = db.invoice_bank_transactions
    now = datetime.now(timezone.utc)
    lease_until = now + timedelta(seconds=60)
    record = {
        "transaction_id": transaction_id, "payload_hash": payload_hash,
        "invoice_id": invoice["id"], "reference": reference,
        "amount": moneylib.as_json(amount), "currency": currency,
        "state": "processing", "lease_until": lease_until,
        "created_at": now, "updated_at": now,
    }
    try:
        await transactions.insert_one(record)
    except DuplicateKeyError:
        previous = await transactions.find_one({"transaction_id": transaction_id}, {"_id": 0})
        if not previous or previous.get("payload_hash") != payload_hash:
            raise HTTPException(409, "transaction_id was already used with different payment data.")
        if previous.get("state") == "applied":
            return {"ok": True, "invoice_id": invoice["id"], "status": "paid",
                    "updated": False, "duplicate": True, "transaction_id": transaction_id}
        if previous.get("state") == "rejected":
            raise HTTPException(409, "This transaction was already rejected.")
        if previous.get("lease_until") and previous["lease_until"] > now:
            return {"ok": True, "invoice_id": invoice["id"], "status": "processing",
                    "updated": False, "duplicate": True, "transaction_id": transaction_id}
        claim = await transactions.update_one(
            {"transaction_id": transaction_id, "payload_hash": payload_hash,
             "state": previous.get("state"), "lease_until": previous.get("lease_until")},
            {"$set": {"state": "processing", "lease_until": lease_until, "updated_at": now}},
        )
        if not claim.modified_count:
            return {"ok": True, "invoice_id": invoice["id"], "status": "processing",
                    "updated": False, "duplicate": True, "transaction_id": transaction_id}

    try:
        if invoice.get("status") == "paid":
            if invoice.get("bank_transaction_id") != transaction_id:
                await transactions.update_one({"transaction_id": transaction_id}, {"$set": {
                    "state": "rejected", "updated_at": datetime.now(timezone.utc),
                }})
                raise HTTPException(409, "Invoice has already been settled by another payment.")
        else:
            await settle_invoice_payment(
                invoice, moneylib.as_json(amount), invoice.get("payment_reference") or reference,
                transaction_id=transaction_id, currency=currency,
            )

        settled = await db.invoices.find_one({"id": invoice["id"]}, {"_id": 0})
        if settled.get("bank_transaction_id") != transaction_id:
            await transactions.update_one({"transaction_id": transaction_id}, {"$set": {
                "state": "rejected", "updated_at": datetime.now(timezone.utc),
            }})
            raise HTTPException(409, "Invoice has already been settled by another payment.")
        await transactions.update_one({"transaction_id": transaction_id}, {"$set": {
            "state": "applied", "applied_at": datetime.now(timezone.utc),
            "lease_until": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
        }})
        await log_financial_event(
            "invoice_bank_payment_applied", {"id": "system", "name": "Bank webhook"},
            "invoice", invoice["id"], before={"status": invoice.get("status")},
            after={"status": "paid", "transaction_id": transaction_id,
                   "reference": reference, "amount": moneylib.as_json(amount), "currency": currency},
            status="success",
        )
        return {"ok": True, "invoice_id": invoice["id"], "status": "paid",
                "updated": invoice.get("status") != "paid", "transaction_id": transaction_id}
    except HTTPException as error:
        if error.status_code >= 500:
            await transactions.update_one({"transaction_id": transaction_id, "state": "processing"}, {"$set": {
                "state": "retryable", "lease_until": datetime.now(timezone.utc),
                "last_error": error.detail, "updated_at": datetime.now(timezone.utc),
            }})
        raise
    except Exception as error:
        await transactions.update_one({"transaction_id": transaction_id, "state": "processing"}, {"$set": {
            "state": "retryable", "lease_until": datetime.now(timezone.utc),
            "last_error": type(error).__name__, "updated_at": datetime.now(timezone.utc),
        }})
        logger.exception("Bank invoice payment processing failed")
        raise HTTPException(503, "Payment processing failed; the bank may retry.") from error


@app.post("/api/v1/payments/bank-webhook")
async def bank_payment_webhook(request: Request):
    enforce_webhook_ip(request)
    configured_secret = os.environ.get("BANK_WEBHOOK_SECRET", "").strip()
    if not configured_secret:
        raise HTTPException(503, "Bank webhook is not configured.")
    raw_body = await request.body()
    signature = request.headers.get("X-Signature", "").strip().removeprefix("sha256=")
    expected_signature = hmac.new(configured_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    signature_ok = bool(signature) and hmac.compare_digest(signature, expected_signature)
    if not signature_ok:
        raise HTTPException(401, "Invalid webhook signature.")
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "Invalid webhook payload.")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid webhook payload.")
    raw_reference = str(payload.get("description") or payload.get("reference") or payload.get("transaction_text") or "").strip()
    match = PAYMENT_REFERENCE_RE.search(raw_reference)
    if not match:
        raise HTTPException(400, "Payment reference not found.")
    reference = match.group(0).upper()
    try:
        amount = moneylib.q(payload.get("amount"))
    except moneylib.MoneyError:
        raise HTTPException(400, "Invalid amount.")
    order = await db.orders.find_one({"payment_reference": reference}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found for payment reference.")
    if amount != moneylib.q(order.get("total")):
        raise HTTPException(409, "Transferred amount does not match order total.")
    if order_payment_fields(order)["paymentStatus"] == "PAID":
        return {"ok": True, "updated": False, "order_id": order["id"]}

    async def settle():
        await _mark_order_bank_paid(order, reference, "bank-webhook")
        return {"ok": True, "updated": True, "order_id": order["id"]}

    event_id = payload.get("transaction_id") or payload.get("id") or payload.get("event_id")
    result = await deduplicated_webhook(f"bank:{reference}", event_id, raw_body, settle)
    return result or {"ok": True, "updated": False, "order_id": order["id"], "duplicate": True}


@api.get("/invoices/{iid}/lines")
async def invoice_lines(
    iid: str, limit: int = Query(100, ge=1, le=200), skip: int = Query(0, ge=0),
    user: dict = Depends(get_current_user),
):
    invoice = await db.invoices.find_one({"id": iid}, {"_id": 0, "supplier_id": 1,
        "line_storage": 1, "line_item_count": 1})
    if not invoice:
        raise HTTPException(404, "Invoice not found.")
    if user.get("role") == "supplier":
        if user.get("supplier_access_role") == "branch_manager" or invoice["supplier_id"] != supplier_owner_id(user):
            raise HTTPException(404, "Invoice not found.")
    elif user.get("role") != "admin":
        raise HTTPException(403, "Not allowed.")
    if invoice.get("line_storage") == "separate":
        total = invoice.get("line_item_count")
        if not isinstance(total, int) or total < 0:
            raise HTTPException(503, "Invoice line item count is invalid; contact support.")
        lines = await db.invoice_line_items.find(
            {"invoice_id": iid}, {"_id": 0, "invoice_id": 0, "position": 0},
        ).sort("position", 1).skip(skip).limit(limit).to_list(limit)
        if len(lines) != min(limit, max(0, total - skip)):
            raise HTTPException(503, "Invoice line items are incomplete; contact support.")
    else:
        legacy = await db.invoices.aggregate([
            {"$match": {"id": iid}},
            {"$project": {
                "_id": 0,
                "line_type": {"$type": "$line_items"},
                "total": {"$cond": [{"$isArray": "$line_items"}, {"$size": "$line_items"}, 0]},
                "items": {"$cond": [{"$isArray": "$line_items"}, {"$slice": ["$line_items", skip, limit]}, []]},
            }},
        ]).to_list(1)
        if not legacy:
            raise HTTPException(404, "Invoice not found.")
        if legacy[0]["line_type"] not in ("array", "missing"):
            raise HTTPException(503, "Invoice line items are invalid; contact support.")
        total, lines = legacy[0]["total"], legacy[0]["items"]
    return {"items": lines, "total": total, "limit": limit, "skip": skip}


@api.get("/invoices/{iid}/pdf")
async def invoice_pdf(iid: str, user: dict = Depends(get_current_user)):
    inv = await db.invoices.find_one({"id": iid}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    if user["role"] == "retailer":
        raise HTTPException(403, "Not allowed")
    if user["role"] == "supplier" and (
        user.get("supplier_access_role") == "branch_manager"
        or inv["supplier_id"] != supplier_owner_id(user)
    ):
        raise HTTPException(404, "Invoice not found")
    pdf_invoice = await _invoice_with_line_items(_decrypt_sensitive_fields(inv))
    pdf_invoice["effective_status"] = effective_status(pdf_invoice)
    pdf = build_invoice_pdf(pdf_invoice)
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", str(inv.get("invoice_no") or iid))
    return StreamingResponse(io.BytesIO(pdf), media_type="application/pdf",
                             headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'})


@api.put("/admin/invoices/{iid}/paid")
async def mark_invoice_paid(iid: str, user: dict = Depends(require_role("admin"))):
    inv = await db.invoices.find_one({"id": iid}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    if inv.get("status") == "paid":
        raise HTTPException(409, "Invoice is already marked as paid.")
    raise HTTPException(409, "Invoice status changes only after a confirmed payment.")


@api.post("/admin/invoices/{iid}/remind")
async def remind_invoice(iid: str, user: dict = Depends(require_role("admin"))):
    inv = await db.invoices.find_one({"id": iid}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    sup = await db.users.find_one({"id": inv["supplier_id"]}, {"_id": 0})
    if not sup or not sup.get("email"):
        raise HTTPException(409, "Distributor has no email address.")
    sent = await _send_invoice_email_notice(
        iid, sup["email"], f"Reminder: commission invoice {inv['invoice_no']}",
        reminder_email_html(_decrypt_sensitive_fields(inv)), "manual_reminder",
    )
    if not sent:
        raise HTTPException(503, "Reminder delivery is uncertain; check the email provider.")
    await notify(
        inv["supplier_id"], f"ინვოისის №{inv['invoice_no']} გადახდის შეხსენება გამოგეგზავნათ.",
        "billing", invoice_id=iid,
        notification_id=f"invoice-manual-reminder-{iid}-{datetime.now(timezone.utc).date().isoformat()}",
    )
    return {"sent": sent, "email": sup["email"]}


@api.post("/admin/invoices/{iid}/send")
async def resend_commission_invoice(iid: str, user: dict = Depends(require_role("admin"))):
    stored = await db.invoices.find_one({"id": iid}, {"_id": 0})
    if not stored:
        raise HTTPException(404, "Invoice not found.")
    supplier = await db.users.find_one({"id": stored["supplier_id"]}, {"_id": 0, "email": 1})
    if not supplier or not supplier.get("email"):
        raise HTTPException(409, "Distributor has no email address.")
    invoice = await _invoice_with_line_items(_decrypt_sensitive_fields(stored))
    sent = await _send_invoice_email_notice(
        iid, supplier["email"], f"Your Distro Logistics commission invoice {invoice['invoice_no']}",
        invoice_email_html(invoice), "invoice", pdf_invoice=invoice,
    )
    if not sent:
        raise HTTPException(503, "Invoice email delivery is uncertain; check the email provider.")
    await log_financial_event("invoice_sent", user, "invoice", iid, after={"supplier_id": invoice["supplier_id"]})
    return {"sent": True}


@api.post("/admin/invoices/generate")
async def admin_generate_invoices(
    background: BackgroundTasks, run_in_background: bool = False,
    user: dict = Depends(require_role("admin")),
):
    if run_in_background:
        background.add_task(do_generate_invoices)
        return {"accepted": True, "created": [], "count": 0}
    created = await do_generate_invoices()
    return {"created": created, "count": len(created)}


@api.post("/admin/suppliers/{supplier_id}/invoices/generate")
async def admin_generate_supplier_invoice(
    supplier_id: str, user: dict = Depends(require_role("admin")),
):
    created = await do_generate_invoices(supplier_id=supplier_id)
    return {"created": created, "count": len(created)}


@api.get("/admin/financials")
async def admin_financials(user: dict = Depends(require_role("admin"))):
    now = datetime.now(timezone.utc)
    platform_now = now.astimezone(moneylib.PLATFORM_TZ)
    cs, cn, clabel, _ = _month_bounds(platform_now.year, platform_now.month)
    window = {"$gte": cs.isoformat(), "$lt": cn.isoformat()}
    commission_fields = {"_id": 0, "supplier_id": 1, "total": 1, "commission_amount": 1, "service_fee": 1,
                         "commission_rate": 1, "fee_value": 1, "source": 1, "status": 1,
                         "commission_status": 1, "items": 1, "invoice_id": 1,
                         "commission_settled": 1, "paid_at_checkout": 1}
    # Three batched queries instead of two queries per supplier.
    suppliers, invs_all, cur_all, chk_all = await asyncio.gather(
        db.users.find({"role": "supplier"}, {"_id": 0, "password_hash": 0}).to_list(1000),
        db.invoices.find({}, {"_id": 0, "line_items": 0}).sort("created_at", -1).to_list(3000),
        db.orders.find({"status": "Delivered", "external_order": {"$ne": True}, "delivered_at": window},
                       commission_fields).to_list(20000),
        db.orders.find({"external_order": {"$ne": True}, "commission_settled": True, "created_at": window},
                       commission_fields).to_list(20000),
    )
    invs_by_supplier, all_cur_by_supplier, cur_by_supplier, chk_by_supplier = {}, {}, {}, {}
    for inv in invs_all:
        invs_by_supplier.setdefault(inv["supplier_id"], []).append(inv)
    for order in cur_all:
        all_cur_by_supplier.setdefault(order.get("supplier_id"), []).append(order)
        if not order.get("invoice_id") and not order.get("commission_settled"):
            cur_by_supplier.setdefault(order.get("supplier_id"), []).append(order)
    for order in chk_all:
        chk_by_supplier.setdefault(order.get("supplier_id"), []).append(order)
    rows = []
    tot_outstanding = tot_accrued = tot_collected = moneylib.ZERO
    for sup in suppliers:
        s_invs = invs_by_supplier.get(sup["id"], [])
        for i in s_invs:
            i["effective_status"] = effective_status(i)
        cur = cur_by_supplier.get(sup["id"], [])
        sales_orders = all_cur_by_supplier.get(sup["id"], [])
        accrued = moneylib.total_sum(moneylib.order_fee(o) for o in cur)
        month_sales = moneylib.total_sum(moneylib.order_net_total(o) for o in sales_orders)
        checkout_collected = moneylib.total_sum(moneylib.order_fee(o) for o in chk_by_supplier.get(sup["id"], []))
        outstanding = moneylib.total_sum(i["amount"] for i in s_invs if i["effective_status"] != "paid")
        collected = moneylib.total_sum(i["amount"] for i in s_invs if i["effective_status"] == "paid") + checkout_collected
        tot_outstanding += outstanding
        tot_accrued += accrued
        tot_collected += collected
        rows.append({"supplier_id": sup["id"], "supplier_name": sup.get("business_name", ""),
                     "email": sup.get("email", ""), "tax_id": sup.get("identification_number", ""),
                     "platform_commission_rate": sup.get("platform_commission_rate"),
                     "frozen": bool(sup.get("billing_frozen")), "month_sales": moneylib.as_json(month_sales),
                     "accrued_commission": moneylib.as_json(accrued),
                     "checkout_collected": moneylib.as_json(checkout_collected),
                     "outstanding": moneylib.as_json(outstanding), "collected": moneylib.as_json(collected),
                     "invoices": s_invs})
    return {"period_label": clabel, "timezone": "Asia/Tbilisi", "suppliers": rows,
            "totals": {"outstanding": moneylib.as_json(tot_outstanding), "accrued": moneylib.as_json(tot_accrued),
                       "collected": moneylib.as_json(tot_collected)}}


@api.get("/admin/financials/audit-log")
async def admin_financial_audit_log(
    status: str = Query("all", pattern="^(all|success|pending|error)$"),
    page: int = Query(1, ge=1, le=1000),
    page_size: int = Query(25, ge=1, le=100),
    user: dict = Depends(require_role("admin")),
):
    legacy_error_actions = ["branch_delete_blocked", "warehouse_delete_blocked"]
    legacy_pending_actions = ["bank_payment_pending"]
    if status == "success":
        query = {"$or": [
            {"status": "success"},
            {"status": {"$exists": False}, "action": {"$nin": legacy_error_actions + legacy_pending_actions}},
        ]}
    elif status == "pending":
        query = {"$or": [
            {"status": "pending"},
            {"status": {"$exists": False}, "action": {"$in": legacy_pending_actions}},
        ]}
    elif status == "error":
        query = {"$or": [
            {"status": "error"},
            {"status": {"$exists": False}, "action": {"$in": legacy_error_actions}},
        ]}
    else:
        query = {}
    audit_query = {"$and": [{"entity": {"$ne": "bank_payment"}}, query]} if query else {
        "entity": {"$ne": "bank_payment"}
    }
    payment_statuses = {
        "success": ["Succeeded", "success", "settled"],
        "pending": ["Pending", "Processing", "pending"],
        "error": ["Failed", "Expired", "Returned", "PartialReturned", "error", "failed"],
    }
    payment_query = {"status": {"$in": payment_statuses[status]}} if status in payment_statuses else {}

    audit_projection = {
        "_id": 0, "id": 1, "action": 1, "entity": 1, "entity_id": 1,
        "actor_id": 1, "actor_name": 1, "at": 1, "status": 1,
        "amount": 1, "currency": 1, "gateway": 1,
    }
    payment_projection = {
        "_id": 0, "id": 1, "retailer_id": 1, "amount": 1, "currency": 1,
        "gateway": 1, "status": 1, "created_at": 1, "updated_at": 1,
    }
    total = await financial_audit_logs.count_documents(audit_query) + await db.bank_payments.count_documents(payment_query)
    candidate_count = page * page_size
    audit_events, payment_rows = await asyncio.gather(
        financial_audit_logs.find(audit_query, audit_projection).sort("at", -1).limit(candidate_count).to_list(candidate_count),
        db.bank_payments.find(payment_query, payment_projection).sort("updated_at", -1).limit(candidate_count).to_list(candidate_count),
    )
    for event in audit_events:
        if not event.get("status"):
            action = event.get("action", "").lower()
            event["status"] = (
                "error" if action in legacy_error_actions
                else "pending" if action in legacy_pending_actions
                else "success"
            )
    events = audit_events + [{
        "id": f"gateway:{payment.get('id', '')}", "action": "bank_payment_checkout",
        "entity": "bank_payment", "entity_id": payment.get("id"),
        "actor_id": payment.get("retailer_id"), "at": payment.get("updated_at") or payment.get("created_at"),
        "status": "success" if payment.get("status") in ("Succeeded", "success", "settled")
        else "pending" if payment.get("status") in ("Pending", "Processing", "pending") else "error",
        "amount": payment.get("amount"), "currency": payment.get("currency", "GEL"),
        "gateway": payment.get("gateway"),
    } for payment in payment_rows]
    events.sort(key=lambda event: event.get("at") or "", reverse=True)
    events = events[(page - 1) * page_size:page * page_size]
    return {"events": events, "total": total, "page": page, "page_size": page_size}


INVOICE_STATUS_KA = {"paid": "გადახდილი", "pending": "მოლოდინში", "overdue": "ვადაგადაცილებული"}


def _embed_logos(logo_rows):
    """Place each owner's logo (or a generated placeholder) in column A of its row."""
    from openpyxl.drawing.image import Image as XlImage
    cache = {}
    for sheet, row_no, owner_id, owner_name in logo_rows:
        if (owner_id, owner_name) not in cache:
            cache[(owner_id, owner_name)] = logo_bytes(owner_id, owner_name, size=48)
        img = XlImage(io.BytesIO(cache[(owner_id, owner_name)]))
        img.width = img.height = 32
        sheet.add_image(img, f"A{row_no}")
        sheet.row_dimensions[row_no].height = 28


@api.get("/export-financials")
@api.get("/admin/financials/export.xlsx")
async def export_financials_xlsx(status: Optional[str] = None, user: dict = Depends(require_role("admin"))):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    if status and status not in ("all", "paid", "pending", "overdue", "unpaid"):
        raise HTTPException(400, "Invalid status filter")
    overview = await admin_financials(user)
    order_fields = {"_id": 0, "retailer_id": 1, "retailer_name": 1, "supplier_id": 1, "supplier_name": 1,
                    "total": 1, "amount_paid": 1, "paid_at_checkout": 1, "payment_status": 1,
                    "external_order": 1}
    delivered, store_names = await asyncio.gather(
        db.orders.find({"status": "Delivered", "external_order": {"$ne": True}}, order_fields).to_list(50000),
        db.users.find({"role": "retailer"}, {"_id": 0, "id": 1, "business_name": 1, "name": 1}).to_list(20000),
    )
    names = {u["id"]: u.get("business_name") or u.get("name", "") for u in store_names}

    logo_rows = []  # (sheet, row number, owner id, owner name) -> logo embedded after data is written
    wb = Workbook()
    summary = wb.active
    summary.title = "შეჯამება"
    summary.append(["ლოგო", "დისტრიბუტორი", "სას. კოდი", "ელ. ფოსტა", "თვის ბრუნვა (ლარი)", "დარიცხული საკომისიო (ლარი)",
                    "მიღებული შეკვეთისას (ლარი)", "გადასახდელი (ლარი)", "სულ გადახდილი (ლარი)", "დაბლოკილია"])
    for row in overview["suppliers"]:
        summary.append([
            "", row["supplier_name"], row["tax_id"], row["email"], row["month_sales"], row["accrued_commission"],
            row["checkout_collected"], row["outstanding"], row["collected"], "დიახ" if row["frozen"] else "არა",
        ])
        logo_rows.append((summary, summary.max_row, row["supplier_id"], row["supplier_name"]))
    totals = overview["totals"]
    summary.append([])
    summary.append(["", "სულ", "", "", "", totals["accrued"], "", totals["outstanding"], totals["collected"], ""])

    invoices = wb.create_sheet("ინვოისები")
    invoices.append(["ლოგო", "ინვოისის №", "დისტრიბუტორი", "სას. კოდი", "ელ. ფოსტა", "პერიოდი", "გამოწერის თარიღი",
                     "გადახდის ვადა", "თანხა (ლარი)", "სტატუსი", "გადახდის თარიღი", "შეკვეთები"])
    for row in overview["suppliers"]:
        for inv in row["invoices"]:
            eff = inv["effective_status"]
            if status == "unpaid" and eff == "paid":
                continue
            if status in ("paid", "pending", "overdue") and eff != status:
                continue
            invoices.append([
                "", inv.get("invoice_no", ""), inv.get("supplier_name", ""), inv.get("supplier_tax_id", ""),
                inv.get("supplier_email", ""), inv.get("period_label", ""), inv.get("issue_label", ""),
                inv.get("due_label", ""), moneylib.as_json(inv["amount"]), INVOICE_STATUS_KA.get(eff, eff),
                (inv.get("paid_at") or "")[:10], inv.get("order_count", 0),
            ])
            logo_rows.append((invoices, invoices.max_row, row["supplier_id"], inv.get("supplier_name", "")))

    balances = wb.create_sheet("ბალანსები")
    balances.append(["ლოგო", "მაღაზია", "დისტრიბუტორი", "ჩაბარებული შეკვეთები", "ბრუნვა (ლარი)", "გადახდილი (ლარი)",
                     "დავალიანება (ლარი)"])
    grouped = {}
    for order in delivered:
        key = (order.get("retailer_id"), order.get("supplier_id"))
        total, balance = order_payment_totals(order)
        entry = grouped.setdefault(key, {"store": names.get(order.get("retailer_id")) or order.get("retailer_name", ""),
                                         "store_id": order.get("retailer_id"),
                                         "supplier": order.get("supplier_name", ""), "orders": 0,
                                         "turnover": moneylib.ZERO, "balance": moneylib.ZERO})
        entry["orders"] += 1
        entry["turnover"] += moneylib.q(total)
        entry["balance"] += moneylib.q(balance)
    for entry in sorted(grouped.values(), key=lambda e: e["balance"], reverse=True):
        balances.append(["", entry["store"], entry["supplier"], entry["orders"], moneylib.as_json(entry["turnover"]),
                         moneylib.as_json(entry["turnover"] - entry["balance"]), moneylib.as_json(entry["balance"])])
        logo_rows.append((balances, balances.max_row, entry["store_id"] or "", entry["store"]))

    await asyncio.to_thread(_embed_logos, logo_rows)

    widths = {"შეჯამება": (10, 28, 16, 28, 20, 26, 26, 20, 22, 14),
              "ინვოისები": (10, 22, 28, 16, 28, 16, 18, 16, 14, 14, 18, 12),
              "ბალანსები": (10, 28, 28, 22, 16, 18, 20)}
    for sheet in wb.worksheets:
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        for index, width in enumerate(widths[sheet.title]):
            sheet.column_dimensions[chr(65 + index)].width = width
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return StreamingResponse(
        buffer, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="financial-report-{status or "all"}.xlsx"'},
    )


FINANCE_STATUS_KA = {
    "paid": "გადახდილი", "unpaid": "გადაუხდელი",
    "partially_paid": "ნაწილობრივ გადახდილი", "overdue": "ვადაგადაცილებული",
}


@api.get("/finance/export.xlsx")
async def export_party_finance_xlsx(
    date_from: Optional[str] = None, date_to: Optional[str] = None,
    payment_status: Optional[str] = None, user: dict = Depends(get_current_user),
):
    """Accountant export of confirmed orders/invoices for the caller's own side, filtered by period."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    for value in (date_from, date_to):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                raise HTTPException(400, "თარიღის ფორმატი არასწორია (YYYY-MM-DD).")
    if payment_status and payment_status != "all" and payment_status not in FINANCE_STATUS_KA:
        raise HTTPException(400, "გადახდის სტატუსი არასწორია.")
    query = {"external_order": {"$ne": True}, "status": {"$in": ["Processing", "In Transit", "Delivered"]}}
    if user["role"] == "supplier":
        require_supplier_permission(user, "finance")
        query["supplier_id"] = supplier_owner_id(user)
        selected_warehouse_id = await supplier_warehouse_id(user)
        if selected_warehouse_id:
            query["warehouse_id"] = selected_warehouse_id
        sales_side = True
    elif user["role"] == "retailer":
        if not effective_store_permissions(user)["canViewFinancials"]:
            raise HTTPException(403, "Permission required: canViewFinancials")
        query["retailer_id"] = store_owner_id(user)
        assigned_branch_id = user.get("assigned_branch_id") if user.get("store_access_role") != "global_admin" else None
        if assigned_branch_id:
            query["branch_id"] = assigned_branch_id
        sales_side = False
    else:
        raise HTTPException(403, "Not allowed")

    orders = await db.orders.find(query, {"_id": 0}).sort("created_at", 1).to_list(20000)
    orders = [
        order for order in orders
        if (not date_from or (moneylib.to_platform_day(order.get("created_at")) or "") >= date_from)
        and (not date_to or (moneylib.to_platform_day(order.get("created_at")) or "9999") <= date_to)
    ]
    supplier_ids = list({order["supplier_id"] for order in orders if order.get("supplier_id")})
    retailer_ids = list({order["retailer_id"] for order in orders if order.get("retailer_id")})
    suppliers = {
        u["id"]: u for u in await db.users.find(
            {"id": {"$in": supplier_ids}}, {"_id": 0, "id": 1, "vat_registered": 1},
        ).to_list(len(supplier_ids) or 1)
    } if supplier_ids else {}
    terms_by_pair = {
        (t["supplier_id"], t["retailer_id"]): t for t in await db.credit_terms.find(
            {"supplier_id": {"$in": supplier_ids}, "retailer_id": {"$in": retailer_ids}}, {"_id": 0},
        ).to_list(5000)
    } if orders else {}

    wb = Workbook()
    sheet = wb.active
    sheet.title = "ინვოისები"
    sheet.append(["ინვოისის №", "თარიღი", "შეკვეთის სტატუსი", "მაღაზია" if sales_side else "დისტრიბუტორი",
                  "ს.კ.", "თანხა დღგ-ს გარეშე (₾)", "დღგ (₾)", "ჯამი (₾)", "გადახდილი (₾)",
                  "ნაშთი (₾)", "გადახდის სტატუსი", "გადახდის ვადა"])
    items_sheet = wb.create_sheet("პროდუქცია")
    items_sheet.append(["ინვოისის №", "პროდუქტი", "რაოდენობა", "ერთეულის ფასი (₾)", "ჯამი (₾)"])
    totals = {"subtotal": moneylib.ZERO, "vat": moneylib.ZERO, "total": moneylib.ZERO,
              "paid": moneylib.ZERO, "balance": moneylib.ZERO}
    for order in orders:
        view = finance_order_view(order, terms_by_pair.get((order.get("supplier_id"), order.get("retailer_id"))))
        if payment_status and payment_status != "all" and view["payment_status"] != payment_status:
            continue
        vat_registered = bool(suppliers.get(order.get("supplier_id"), {}).get("vat_registered"))
        total = moneylib.q(view["total"])
        vat = (total * 18 / 118).quantize(moneylib.CENT, rounding=ROUND_HALF_UP) if vat_registered else moneylib.ZERO
        subtotal = total - vat
        paid, balance = moneylib.q(view["amount_paid"]), moneylib.q(view["balance_due"])
        counterparty = order.get("retailer_name") if sales_side else order.get("supplier_name")
        tax_id = order.get("retailer_tax_id") if sales_side else order.get("supplier_tax_id")
        sheet.append([
            order.get("order_no", ""), str(order.get("created_at") or "")[:10],
            {"Processing": "დამტკიცებულია", "In Transit": "გზაშია", "Delivered": "მიწოდებულია"}.get(order["status"], order["status"]),
            counterparty or "", tax_id or "", moneylib.as_json(subtotal), moneylib.as_json(vat),
            moneylib.as_json(total), moneylib.as_json(paid), moneylib.as_json(balance),
            FINANCE_STATUS_KA[view["payment_status"]],
            str(view.get("payment_due_date") or "")[:10],
        ])
        for item in order.get("items", []):
            quantity, price = item.get("quantity", 0), moneylib.amount_or_zero(item.get("unit_price"))
            items_sheet.append([order.get("order_no", ""), item.get("name") or item.get("product_name", ""),
                                quantity, moneylib.as_json(price), moneylib.as_json(moneylib.q(price * Decimal(str(quantity or 0))))])
        for key, amount in zip(totals, (subtotal, vat, total, paid, balance)):
            totals[key] += amount
    sheet.append([])
    sheet.append(["სულ", "", "", "", "", *(moneylib.as_json(totals[k]) for k in ("subtotal", "vat", "total", "paid")),
                  moneylib.as_json(totals["balance"]), "", ""])
    for ws, widths in ((sheet, (18, 12, 18, 28, 14, 20, 12, 14, 14, 14, 20, 14)), (items_sheet, (18, 36, 12, 18, 14))):
        for cell in ws[1]:
            cell.font = Font(bold=True)
        ws.freeze_panes = "A2"
        for index, width in enumerate(widths):
            ws.column_dimensions[chr(65 + index)].width = width
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    name = f"finance-{date_from or 'start'}_{date_to or 'today'}.xlsx"
    return StreamingResponse(
        buffer, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


def _check_cron_auth(authorization):
    expected = os.environ.get("WEBHOOK_CRON_SECRET", "")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Unauthorized")
    token = authorization.split(" ", 1)[1]
    if not expected or not secrets.compare_digest(token, expected):
        raise HTTPException(401, "Unauthorized")


@api.post("/cron/generate-invoices")
async def cron_generate_invoices(background: BackgroundTasks, authorization: Optional[str] = Header(None)):
    # Cron endpoints must ack 2xx immediately; enqueue/background the actual work.
    _check_cron_auth(authorization)
    background.add_task(do_generate_invoices)
    return {"accepted": True}


@api.post("/cron/billing-check")
async def cron_billing_check(background: BackgroundTasks, authorization: Optional[str] = Header(None)):
    # Cron endpoints must ack 2xx immediately; enqueue/background the actual work.
    _check_cron_auth(authorization)
    background.add_task(do_billing_check)
    return {"accepted": True}


# ---------- saved payment cards ----------
async def _clear_saved_card_metadata(user_id: str) -> None:
    await db.users.update_one({"id": user_id}, {"$unset": {
        "payment_cards": "", "card_token": "", "card_verified": "", "card_brand": "",
        "card_last4": "", "card_expiry": "", "card_name": "", "card_sim_status": "",
    }})


@api.post("/payments/cards")
async def add_card(user: dict = Depends(get_current_user)):
    raise HTTPException(503, {
        "code": "CARD_ON_FILE_UNAVAILABLE",
        "message": "Saved-card validation is unavailable. Use a bank-hosted checkout instead.",
    })


@api.get("/payments/cards")
async def get_card(user: dict = Depends(get_current_user)):
    return {"card": None, "cards": [], "available": False}


@api.delete("/payments/cards/{card_id}")
async def delete_card_by_id(card_id: str, user: dict = Depends(get_current_user)):
    await _clear_saved_card_metadata(user["id"])
    return {"ok": True, "cards": []}


@api.delete("/payments/cards")
async def delete_card(user: dict = Depends(get_current_user)):
    await _clear_saved_card_metadata(user["id"])
    return {"ok": True}


@api.get("/payments/payouts")
async def list_payouts(user: dict = Depends(get_current_user)):
    if user["role"] == "supplier":
        q = {"supplier_id": user["id"]}
    elif user["role"] == "admin":
        q = {}
    else:
        raise HTTPException(403, "Not allowed")
    return await db.payouts.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)


app.add_middleware(CORSMiddleware, allow_credentials=False,
                   allow_origins=safeguards.parse_cors_origins(os.environ),
                   allow_methods=["*"], allow_headers=["*"], expose_headers=["X-Total-Count"])
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def force_utf8_charset(request: Request, call_next):
    response = await call_next(request)
    ctype = response.headers.get("content-type", "")
    base = ctype.split(";")[0].strip().lower()
    if "charset" not in ctype.lower() and (base.startswith("text/") or base in ("application/json", "application/javascript")):
        response.headers["content-type"] = f"{base}; charset=utf-8"
    return response


@app.exception_handler(moneylib.MoneyError)
async def money_error_handler(request: Request, exc: moneylib.MoneyError):
    # A corrupt stored amount must fail the report loudly instead of being summed as 0.
    logging.getLogger("server").error("Invalid financial amount on %s: %s", request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Financial data integrity error: a stored amount is missing or invalid."},
        headers={"Access-Control-Allow-Origin": "*"},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # Raised errors are handled outside CORSMiddleware, so add the headers here
    # to keep the browser from masking the real 500 as a CORS failure.
    logging.getLogger("server").exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
        headers={"Access-Control-Allow-Origin": "*"},
    )


PERFORMANCE_INDEXES = [
    ("orders", [("created_at", -1), ("id", -1)]),
    ("orders", [("supplier_id", 1), ("created_at", -1)]),
    ("orders", [("supplier_id", 1), ("status", 1), ("delivered_at", 1)]),
    ("orders", [("retailer_id", 1), ("branch_id", 1), ("created_at", -1)]),
    ("orders", [("id", 1)]),
    ("orders", [("invoice_id", 1)]),
    ("orders", [("warehouse_id", 1), ("status", 1)]),
    ("invoices", [("id", 1)]),
    ("invoices", [("supplier_id", 1), ("created_at", -1)]),
    ("invoices", [("status", 1), ("due_date", 1)]),
    ("invoices", [("supplier_id", 1), ("period", 1)]),
    ("notifications", [("user_id", 1), ("created_at", -1)]),
    ("notifications", [("user_id", 1), ("read", 1)]),
    ("broadcast_campaigns", [("created_at", -1)]),
    ("broadcast_campaigns", [("status", 1), ("updated_at", 1)]),
    ("push_subscriptions", [("user_id", 1)]),
    ("push_subscriptions", [("endpoint", 1)]),
    ("users", [("id", 1)]),
    ("users", [("role", 1)]),
    ("products", [("id", 1)]),
    ("messages", [("order_id", 1), ("created_at", 1)]),
    ("drivers", [("supplier_id", 1), ("warehouse_id", 1)]),
    ("supplier_warehouses", [("supplier_id", 1), ("active", 1)]),
    ("store_expenses", [("retailer_id", 1), ("expense_date", -1)]),
]


async def ensure_performance_indexes():
    """Idempotent; a failing index (for example on legacy data) must never block startup."""
    for collection, keys in PERFORMANCE_INDEXES:
        try:
            await db[collection].create_index(keys, background=True)
        except Exception:
            logger.exception("Could not create index %s on %s", keys, collection)


async def ensure_startup_indexes():
    """Non-critical indexes, created concurrently after the server is already serving requests."""
    async def safe(coro, label):
        try:
            await coro
        except Exception:
            logger.exception("Startup index step failed: %s", label)

    async def reset_indexes():
        info = await db.password_resets.index_information()
        if "token_hash_1" in info:
            await db.password_resets.drop_index("token_hash_1")
        await db.password_resets.create_index("email")
        await db.password_resets.create_index("expires_at", expireAfterSeconds=0)

    steps = [
        ("email_otps.email", db.email_otps.create_index("email", unique=True)),
        ("bank_payments.id", db.bank_payments.create_index("id", unique=True)),
        ("bank_payments.pay_id", db.bank_payments.create_index("pay_id", unique=True)),
        ("product_returns.id", db.product_returns.create_index("id", unique=True)),
        ("commission_ledger.pending", db.commission_ledger.create_index(
            [("supplier_id", 1), ("settlement_status", 1), ("available_period", 1)])),
        ("product_returns.supplier_status", db.product_returns.create_index([("supplier_id", 1), ("status", 1), ("created_at", -1)])),
        ("product_returns.store_history", db.product_returns.create_index([("retailer_id", 1), ("created_at", -1)])),
        ("product_returns.order_line", db.product_returns.create_index([("order_id", 1), ("product_id", 1), ("status", 1)])),
        ("inventory_movements.id", db.inventory_movements.create_index("id", unique=True)),
        ("webhook_events.ttl", db.webhook_events.create_index("received_at", expireAfterSeconds=30 * 86400)),
        ("idempotency_keys.ttl", db.idempotency_keys.create_index("created_at", expireAfterSeconds=86400)),
        ("password_resets", reset_indexes()),
        ("store_distributor_connections", db.store_distributor_connections.create_index(
            [("store_id", 1), ("distributor_id", 1)], unique=True)),
        ("custom_prices", db.custom_prices.create_index(
            [("distributor_id", 1), ("store_id", 1), ("product_id", 1)], unique=True)),
        ("product_offers.current", db.product_offers.create_index(
            [("distributor_id", 1), ("store_id", 1), ("product_id", 1)], unique=True)),
        ("product_offer_history.timeline", db.product_offer_history.create_index(
            [("distributor_id", 1), ("store_id", 1), ("at", -1)])),
        ("login_throttle.ttl", db.login_throttle.create_index("expires_at", expireAfterSeconds=0)),
        ("product_promotions.window", db.product_promotions.create_index(
            [("distributor_id", 1), ("status", 1), ("ends_at", 1)])),
        ("products.supplier_id", db.products.create_index("supplier_id")),
        ("products.category", db.products.create_index([("category", 1), ("supplier_id", 1)])),
        ("market_price_benchmarks.fingerprint", db.market_price_benchmarks.create_index("fingerprint", unique=True)),
        ("market_price_benchmarks.product_observed", db.market_price_benchmarks.create_index(
            [("product_id", 1), ("status", 1), ("observed_at", -1)])),
        ("users.role_cities", db.users.create_index([("role", 1), ("cities", 1)])),
        ("orders.retailer_id", db.orders.create_index("retailer_id")),
        ("orders.supplier_id", db.orders.create_index("supplier_id")),
        ("drivers", db.drivers.create_index([("supplier_id", 1), ("name", 1)])),
        ("saved_contacts", db.saved_contacts.create_index([("owner_id", 1), ("id", 1)], unique=True)),
        ("delivery_routes.updated", db.delivery_routes.create_index([("supplier_id", 1), ("updated_at", -1)])),
        ("delivery_routes.share", db.delivery_routes.create_index("share_token_hash", sparse=True)),
    ]
    await asyncio.gather(*(safe(coro, label) for label, coro in steps))
    await ensure_performance_indexes()


async def clear_simulated_payment_cards():
    fields = (
        "payment_cards", "card_token", "card_verified", "card_brand", "card_last4",
        "card_expiry", "card_name", "card_sim_status",
    )
    query = {"$or": [{field: {"$exists": True}} for field in fields]}
    result = await db.users.update_many(query, {"$unset": {field: "" for field in fields}})
    if result.modified_count:
        logger.warning("Removed simulated saved-card metadata from %d user accounts", result.modified_count)


async def migrate_sensitive_fields():
    encryption_enabled = bool(os.environ.get("FIELD_ENCRYPTION_KEY", "").strip())

    async def migrate(collection_name, query, projection, field_names):
        if not encryption_enabled:
            return
        collection = db[collection_name]
        operations = []

        async def flush():
            if operations:
                await asyncio.gather(*(collection.update_one(selector, update)
                                       for selector, update in operations))

        async for document in collection.find(query, projection):
            encrypted = _encrypt_sensitive_fields(document)
            updates = {field: encrypted[field] for field in field_names
                       if field in encrypted and encrypted.get(field) != document.get(field)}
            if updates:
                operations.append(({"_id": document["_id"]}, {"$set": updates}))
            if len(operations) >= 100:
                await flush()
                operations = []
        await flush()

    await migrate(
        "users", {"$or": [{"iban": {"$exists": True}}, {"bank_accounts": {"$exists": True}}]},
        {"_id": 1, "iban": 1, "bank_accounts": 1}, ("iban", "bank_accounts"),
    )
    await migrate(
        "orders", {"$or": [{"bank_account_snapshot": {"$exists": True}},
                            {"platform_split.platform_iban": {"$exists": True}}]},
        {"_id": 1, "bank_account_snapshot": 1, "platform_split": 1},
        ("bank_account_snapshot", "platform_split"),
    )
    await migrate(
        "settings", {"issuer_iban": {"$exists": True}},
        {"_id": 1, "issuer_iban": 1}, ("issuer_iban",),
    )
    await migrate(
        "invoices", {"issuer_iban": {"$exists": True}},
        {"_id": 1, "issuer_iban": 1}, ("issuer_iban",),
    )
    invoices = db.invoices.find(
        {"payment_reference": {"$type": "string"}, "payment_reference_normalized": {"$exists": False}},
        {"_id": 1, "payment_reference": 1},
    )
    async for invoice in invoices:
        await db.invoices.update_one(
            {"_id": invoice["_id"]},
            {"$set": {"payment_reference_normalized": invoice["payment_reference"].strip().casefold()}},
        )


async def run_background_startup():
    """Idempotent migrations and backfills; none of them gate request handling."""
    async def step(fn, label):
        try:
            await fn()
        except Exception:
            logger.exception("Background startup step failed: %s", label)

    async def seed_categories():
        existing = {c["name"] async for c in db.categories.find({}, {"_id": 0, "name": 1})}
        missing = [n for n in DEFAULT_CATEGORY_NAMES if n not in existing]
        if missing:
            await db.categories.insert_many([{"id": str(uuid.uuid4()), "name": c} for c in missing])

    async def backfill_product_categories():
        # One-time/idempotent: attach category + category_id to products missing either.
        missing = {"$or": [
            {"category_id": {"$exists": False}}, {"category_id": None}, {"category_id": ""},
            {"category": {"$exists": False}}, {"category": None}, {"category": ""},
        ]}
        products = await db.products.find(missing, {"_id": 0, "id": 1, "name": 1, "category": 1, "supplier_id": 1}).to_list(50000)
        cache = {}
        fixed = 0
        for product in products:
            if not product.get("supplier_id"):
                continue
            key = (product["supplier_id"], product.get("name", ""), product.get("category") or "")
            if key not in cache:
                cache[key] = await smart_category_details_for(
                    product.get("name", ""), product.get("category"), business_id=product["supplier_id"],
                )
            category, category_id = cache[key]
            if category_id:
                await db.products.update_one(
                    {"id": product["id"]}, {"$set": {"category": category, "category_id": category_id}},
                )
                fixed += 1
        if fixed:
            logger.info("Backfilled categories for %d products", fixed)

    await asyncio.gather(
        step(backfill_product_categories, "product category backfill"),
        step(lambda: migrate_product_media(db), "product media backfill"),
        step(backfill_existing_admin_contacts, "existing admin contacts"),
        step(ensure_startup_indexes, "indexes"),
        step(lambda: migrate_store_finance(db), "store finance"),
        step(lambda: migrate_store_branches(db), "store branches"),
        step(lambda: migrate_supplier_warehouses(db), "supplier warehouses"),
        step(seed_categories, "categories"),
        step(get_settings, "settings"),
        step(_recover_broadcasts, "broadcast recovery"),
    )


async def wait_for_database():
    attempts = int(os.environ.get("MONGO_STARTUP_RETRIES", "5"))
    for attempt in range(1, attempts + 1):
        try:
            await client.admin.command("ping")
            if audit_client is not None:
                await audit_client.admin.command("ping")
            return
        except Exception as exc:
            # Never log mongo_url: it contains the credentials.
            logger.error(
                "MongoDB unreachable (attempt %s/%s): %s. If this persists, check the Atlas Network Access "
                "allowlist includes this server's public IP and that MONGO_URL is correct.",
                attempt, attempts, type(exc).__name__,
            )
            if attempt == attempts:
                raise
            await asyncio.sleep(min(2 ** attempt, 15))


@app.on_event("startup")
async def startup():
    # Only what must exist before the first request is awaited here; every round trip to a hosted
    # database costs hundreds of ms, so the rest runs in the background.
    safeguards.validate_production_environment(os.environ)
    await wait_for_database()
    await web_push.get_vapid(db)
    await migrate_sensitive_fields()
    await clear_simulated_payment_cards()
    await db.commission_ledger.create_index("id", unique=True)
    await db.invoices.create_index("invoice_no", unique=True, sparse=True)
    await db.invoice_line_items.create_index([("invoice_id", 1), ("position", 1)], unique=True)
    await db.notifications.create_index("id", unique=True)
    await db.account_email_outbox.create_index("id", unique=True)
    await db.account_email_outbox.create_index([("status", 1), ("next_attempt_at", 1)])
    await db.account_activity.create_index([("target_user_id", 1), ("created_at", -1)])
    await db.invoices.create_index("payment_reference_normalized", unique=True, sparse=True)
    await db.invoice_bank_transactions.create_index("transaction_id", unique=True)
    await db.users.create_index("email", unique=True)
    if os.environ.get("PURGE_LEGACY_DEMO_ACCOUNTS", "").strip().lower() in {"1", "true", "yes"}:
        try:
            await purge_demo_accounts(db)
        except Exception:
            logger.exception("Could not purge demo accounts")
    try:
        admin_result = await ensure_admin_account(db, hash_password, verify_password)
        if admin_result in ("created", "updated"):
            logger.info("Primary admin account %s", admin_result)
    except Exception:
        logger.exception("Could not ensure the primary admin account")
    app.state.index_task = asyncio.create_task(run_background_startup())
    if os.environ.get("BILLING_SCHEDULER", "1") != "0":
        app.state.billing_task = asyncio.create_task(billing_scheduler_loop())
        app.state.suspension_task = asyncio.create_task(suspension_scheduler_loop())
        app.state.promo_task = asyncio.create_task(promotion_expiry_loop())
        if os.environ.get("IMAGE_BACKFILL", "1") != "0":
            app.state.image_task = asyncio.create_task(product_images.image_backfill_loop(db))
    app.state.account_email_task = asyncio.create_task(account_email_outbox.run(db, try_send_email_detailed))


@app.on_event("shutdown")
async def shutdown():
    task = getattr(app.state, "billing_task", None)
    if task:
        task.cancel()
    suspension_task = getattr(app.state, "suspension_task", None)
    if suspension_task:
        suspension_task.cancel()
    promo_task = getattr(app.state, "promo_task", None)
    if promo_task:
        promo_task.cancel()
    image_task = getattr(app.state, "image_task", None)
    if image_task:
        image_task.cancel()
    account_email_task = getattr(app.state, "account_email_task", None)
    if account_email_task:
        account_email_task.cancel()
    client.close()
    if audit_client is not None:
        audit_client.close()


IMPORT_HEADERS = {
    "name": "name", "product": "name", "product_name": "name", "სახელი": "name",
    "დასახელება": "name", "პროდუქტი": "name", "პროდუქტის_სახელი": "name",
    "პროდუქტის_დასახელება": "name",
    "id": "external_id", "product_id": "external_id", "external_id": "external_id",
    "პროდუქტის_კოდი": "external_id", "sku": "sku", "item_number": "sku", "კოდი": "sku",
    "barcode": "barcode", "bar_code": "barcode", "ean": "barcode", "gtin": "barcode",
    "შტრიხკოდი": "barcode", "ბარკოდი": "barcode",
    "category": "category", "კატეგორია": "category",
    "city": "city", "ქალაქი": "city",
    "price": "price_per_unit", "unit_price": "price_per_unit",
    "price_per_unit": "price_per_unit", "ფასი": "price_per_unit",
    "ერთეულის_ფასი": "price_per_unit", "ფასი_ერთეულზე": "price_per_unit",
    "moq": "moq", "min_qty": "moq", "minimum_order_quantity": "moq",
    "მინ_შეკვეთა": "moq", "მინიმალური_შეკვეთა": "moq", "მინ_რაოდენობა": "moq",
    "მინიმალური_რაოდენობა": "moq", "minimum_quantity": "moq", "minimum_stock": "moq",
    "min_stock": "moq", "minimum_stock_level": "moq", "reorder_level": "moq",
    "მინიმალური_მარაგი": "moq", "მინ_მარაგი": "moq", "მარაგის_მინიმალური_დონე": "moq",
    "stock": "stock", "მარაგი": "stock", "მარაგის_რაოდენობა": "stock", "ნაშთი": "stock", "რაოდენობა": "stock",
    "quantity": "stock", "qty": "stock", "current_stock": "stock", "available_quantity": "stock",
    "რაოდენობა_მარაგში": "stock", "მიმდინარე_მარაგი": "stock",
    "unit": "unit", "unit_of_measure": "unit", "ერთეული": "unit", "საზომი_ერთეული": "unit",
    "image": "image", "image_url": "image", "სურათი": "image", "სურათის_url": "image",
    "description": "description", "აღწერა": "description",
    "tier_pricing": "tier_pricing", "მოცულობითი_ფასები": "tier_pricing",
}

IMPORT_FIELD_LABELS = {
    "name": "სახელი", "category": "კატეგორია", "city": "ქალაქი",
    "price_per_unit": "ფასი", "moq": "მინიმალური შეკვეთა", "stock": "მარაგი",
    "image": "სურათი", "description": "აღწერა", "tier_pricing": "მოცულობითი ფასები",
    "sku": "SKU / კოდი", "barcode": "შტრიხკოდი", "unit": "საზომი ერთეული",
    "external_id": "პროდუქტის ID",
}


def _import_key(name: str, category: str) -> tuple:
    return (" ".join(name.casefold().split()), " ".join(category.casefold().split()))


def _import_error(row: int, column: str, message: str) -> dict:
    return {"row": row, "column": column, "message": message}


async def _read_import_file(file: UploadFile, mapping_json: str = "") -> tuple:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".xlsx", ".xls", ".csv", ".txt"):
        raise HTTPException(400, "ფაილის ფორმატი არასწორია. ატვირთეთ Excel-ის (.xlsx, .xls), CSV (.csv) ან ტექსტური (.txt) ფაილი.")

    contents = await file.read()
    if not contents or not contents.strip():
        raise HTTPException(400, "ფაილი ცარიელია ან მასში მონაცემები ვერ მოიძებნა.")

    try:
        if suffix in (".csv", ".txt"):
            frame = pd.read_csv(io.BytesIO(contents), encoding="utf-8-sig", dtype=object, sep=None, engine="python")
        else:
            frame = pd.read_excel(io.BytesIO(contents), dtype=object)
    except UnicodeDecodeError:
        logger.info("Product CSV upload rejected because it is not valid UTF-8")
        raise HTTPException(400, "CSV ფაილი UTF-8 კოდირებით უნდა იყოს შენახული.")
    except (pd.errors.ParserError, ValueError, OSError):
        logger.info("Product import file is malformed or unreadable")
        raise HTTPException(400, "ფაილი დაზიანებულია ან მისი წაკითხვა ვერ მოხერხდა. გადაამოწმეთ ფაილი და სცადეთ ხელახლა.")
    except Exception:
        logger.exception("Product import file could not be parsed")
        raise HTTPException(400, "ფაილი დაზიანებულია ან მისი წაკითხვა ვერ მოხერხდა. გადაამოწმეთ ფაილი და სცადეთ ხელახლა.")

    if frame.empty or len(frame.columns) == 0:
        raise HTTPException(400, "ფაილი ცარიელია ან მასში მონაცემები ვერ მოიძებნა.")

    frame.columns = [str(column).replace("\ufeff", "").strip() for column in frame.columns]
    frame = frame.astype(object).where(pd.notnull(frame), None)
    columns = list(frame.columns)
    mapping = {}
    for column in columns:
        normalized = "_".join(column.casefold().replace("_", " ").split())
        field = IMPORT_HEADERS.get(normalized)
        if field and field not in mapping:
            mapping[field] = column
    if mapping_json:
        try:
            requested_mapping = json.loads(mapping_json)
        except json.JSONDecodeError:
            raise HTTPException(400, "სვეტების შესაბამისობა არასწორია. აირჩიეთ სვეტები ხელახლა.")
        if not isinstance(requested_mapping, dict):
            raise HTTPException(400, "სვეტების შესაბამისობა არასწორია. აირჩიეთ სვეტები ხელახლა.")
        allowed_fields = set(IMPORT_FIELD_LABELS)
        mapping = {}
        for field, column in requested_mapping.items():
            if field not in allowed_fields or column in (None, ""):
                continue
            if column not in columns:
                raise HTTPException(400, "არჩეული სვეტი ფაილში ვერ მოიძებნა. აირჩიეთ სვეტები ხელახლა.")
            mapping[field] = column

    missing_columns = sorted({"name"} - set(mapping))
    rows, errors = [], []
    for row_number, source in enumerate(frame.to_dict(orient="records"), start=2):
        values = {field: source.get(column) for field, column in mapping.items()}
        values = {
            field: value for field, value in values.items()
            if value is not None and str(value).strip() != ""
        }
        if not values:
            continue

        missing_values = [field for field in ("name",) if field not in values]
        if missing_values:
            for field in missing_values:
                errors.append(_import_error(
                    row_number, IMPORT_FIELD_LABELS[field],
                    "პროდუქტის სახელი სავალდებულოა." if field == "name" else "ეს ველი სავალდებულოა.",
                ))
            continue

        for field in ("name", "category", "city", "image", "description", "sku", "barcode", "unit", "external_id"):
            if field in values:
                values[field] = str(values[field]).strip()
        if values.get("tier_pricing") and isinstance(values["tier_pricing"], str):
            try:
                values["tier_pricing"] = json.loads(values["tier_pricing"])
            except json.JSONDecodeError:
                errors.append(_import_error(row_number, IMPORT_FIELD_LABELS["tier_pricing"], "მიუთითეთ სწორი JSON სია."))
                continue

        try:
            row_data = ProductImportRow.model_validate(values).model_dump(exclude_unset=True, exclude_none=True)
            row_data["_category_inferred"] = not row_data.get("category")
            row_data.setdefault("category", "Other")
            row_data["_row"] = row_number
            rows.append(row_data)
        except ValidationError as exc:
            for issue in exc.errors():
                field = issue["loc"][0] if issue.get("loc") else ""
                label = IMPORT_FIELD_LABELS.get(field, "მონაცემები")
                if issue["type"] == "missing":
                    message = "სავალდებულო სვეტი ან მნიშვნელობა აკლია."
                elif field == "price_per_unit":
                    message = "მიუთითეთ სწორი რიცხვითი ფასი."
                elif field in ("moq", "stock"):
                    message = "მიუთითეთ მთელი რიცხვი."
                else:
                    message = "მნიშვნელობის ფორმატი არასწორია."
                errors.append(_import_error(row_number, label, message))

    if not rows and not errors and not missing_columns:
        raise HTTPException(400, "ფაილი ცარიელია ან მასში მონაცემები ვერ მოიძებნა.")
    metadata = {
        "columns": columns,
        "mapping": mapping,
        "missing_columns": missing_columns,
        "unmapped_columns": [column for column in columns if column not in mapping.values()],
    }
    return rows, errors, metadata


def _identity_value(value: Optional[str]) -> str:
    return " ".join(str(value or "").casefold().split())


def _primary_import_key(row: dict) -> Optional[tuple]:
    for field in ("external_id", "barcode", "sku"):
        if row.get(field):
            return field, _identity_value(row[field])
    if row.get("name") and row.get("_category_inferred"):
        return "name", " ".join(row["name"].casefold().split())
    if row.get("name") and row.get("category"):
        return "name_category", _import_key(row["name"], row["category"])
    return None


def _plan_product_import(rows: list, existing: list) -> tuple:
    errors, unique_rows, seen_rows = [], [], {}
    duplicate_count = 0
    for row in rows:
        key = _primary_import_key(row)
        row_number = row["_row"]
        if not key:
            errors.append(_import_error(row_number, "პროდუქტის კოდი", "მიუთითეთ პროდუქტის სახელი და კატეგორია, ან SKU/შტრიხკოდი."))
            continue
        previous = seen_rows.get(key)
        if previous:
            differences = [
                field for field in set(previous) & set(row)
                if field != "_row" and previous[field] != row[field]
            ]
            if differences:
                labels = ", ".join(IMPORT_FIELD_LABELS.get(field, field) for field in differences)
                errors.append(_import_error(row_number, labels, "ერთი და იმავე პროდუქტის ჩანაწერები ერთმანეთს ეწინააღმდეგება."))
                continue
            previous.update({field: value for field, value in row.items() if field != "_row"})
            duplicate_count += 1
            continue
        seen_rows[key] = dict(row)
        unique_rows.append(seen_rows[key])

    index = {}
    for product in existing:
        for field in ("id", "external_id", "sku", "barcode"):
            value = _identity_value(product.get(field))
            if value:
                index.setdefault((field, value), []).append(product)
        if product.get("name") and product.get("category"):
            index.setdefault(("name_category", _import_key(product["name"], product["category"])), []).append(product)
        if product.get("name"):
            index.setdefault(("name", " ".join(product["name"].casefold().split())), []).append(product)

    plan, claimed_ids = [], {}
    for row in unique_rows:
        stable_keys = [
            (field, _identity_value(row[field]))
            for field in ("external_id", "barcode", "sku") if row.get(field)
        ]
        if row.get("external_id"):
            stable_keys.append(("id", _identity_value(row["external_id"])))
        if row.get("name") and row.get("_category_inferred"):
            name_key = ("name", " ".join(row["name"].casefold().split()))
        else:
            name_key = ("name_category", _import_key(row["name"], row["category"])) if row.get("name") and row.get("category") else None
        stable_matches = {p["id"]: p for key in stable_keys for p in index.get(key, [])}
        name_matches = {p["id"]: p for key in ([name_key] if name_key else []) for p in index.get(key, [])}
        candidates = stable_matches or name_matches
        if stable_matches and name_matches and set(stable_matches) != set(name_matches):
            errors.append(_import_error(row["_row"], "SKU / შტრიხკოდი", "იდენტიფიკატორი და სახელი სხვადასხვა პროდუქტს ემთხვევა."))
            continue
        if len(candidates) > 1:
            errors.append(_import_error(row["_row"], "SKU / შტრიხკოდი", "ეს იდენტიფიკატორი ერთზე მეტ პროდუქტს შეესაბამება."))
            continue
        match = next(iter(candidates.values()), None)
        if match and match["id"] in claimed_ids:
            errors.append(_import_error(row["_row"], "SKU / შტრიხკოდი", "ფაილის რამდენიმე სტრიქონი ერთ არსებულ პროდუქტს ემთხვევა."))
            continue
        if match and not set(row) - {"_row", "external_id", "sku", "barcode"}:
            errors.append(_import_error(row["_row"], "მონაცემები", "არსებული პროდუქტის განახლებისთვის მიუთითეთ ფასი, მარაგი ან სხვა ველი."))
            continue
        if match:
            claimed_ids[match["id"]] = row["_row"]
        else:
            row.setdefault("price_per_unit", 0)
            row.setdefault("stock", 0)
            row.setdefault("moq", 1)
        plan.append({"row": row, "match": match})
    return plan, errors, duplicate_count


async def _prepare_product_import(file: UploadFile, mapping: str, user: dict) -> tuple:
    rows, errors, metadata = await _read_import_file(file, mapping)
    for field in metadata["missing_columns"]:
        errors.append(_import_error(1, IMPORT_FIELD_LABELS[field], "შეარჩიეთ შესაბამისი სვეტი."))
    existing = await db.products.find({"supplier_id": supplier_owner_id(user)}, {"_id": 0}).to_list(None)
    plan, plan_errors, duplicate_count = _plan_product_import(rows, existing)
    return plan, errors + plan_errors, duplicate_count, metadata


async def _product_import_warehouse_id(user: dict, requested_id: Optional[str]) -> Optional[str]:
    if getattr(db, "supplier_warehouses", None) is None:
        return None
    selected_id = await supplier_warehouse_id(user, requested_id)
    if selected_id:
        return selected_id
    owner_id = supplier_owner_id(user)
    warehouse_query = {"supplier_id": owner_id, "active": True}
    warehouse = await db.supplier_warehouses.find_one(
        {**warehouse_query, "is_default": True}, {"_id": 0, "id": 1},
    )
    if not warehouse:
        warehouses = await db.supplier_warehouses.find(
            warehouse_query, {"_id": 0, "id": 1},
        ).sort("created_at", 1).to_list(1)
        warehouse = warehouses[0] if warehouses else None
    # No active warehouse: import into the central pool instead of blocking.
    return warehouse["id"] if warehouse else None


@api.post("/products/import-preview")
async def preview_product_import(
    file: UploadFile = File(...), mapping: str = Form(""),
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "inventory")
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can import shared product records.")
    await _product_import_warehouse_id(user, warehouse_id)
    try:
        plan, errors, duplicate_count, metadata = await _prepare_product_import(file, mapping, user)
        updates = sum(item["match"] is not None for item in plan)
        return {
            **metadata, "valid_count": len(plan), "new_count": len(plan) - updates,
            "update_count": updates, "duplicate_count": duplicate_count, "errors": errors,
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Product import preview failed")
        raise HTTPException(500, "მონაცემების დამუშავება ვერ მოხერხდა. გთხოვთ, სცადოთ ხელახლა.")


@api.post("/products/upload-excel")
async def upload_excel(
    file: UploadFile = File(...), mapping: str = Form(""),
    stock_mode: str = Form("replace"),
    warehouse_id: Optional[str] = None,
    user: dict = Depends(require_role("supplier")),
):
    require_supplier_permission(user, "inventory")
    if user.get("supplier_access_role", "global_admin") != "global_admin":
        raise HTTPException(403, "Only the distributor owner can import shared product records.")
    if stock_mode not in ("add", "replace", "new_only"):
        raise HTTPException(400, "მარაგის რეჟიმი არასწორია. აირჩიეთ „დამატება“, „ჩანაცვლება“ ან „მხოლოდ ახალი“.")
    add_stock = stock_mode == "add"
    new_only = stock_mode == "new_only"
    owner_id = supplier_owner_id(user)
    selected_warehouse_id = await _product_import_warehouse_id(user, warehouse_id)
    try:
        plan, errors, duplicate_count, _ = await _prepare_product_import(file, mapping, user)
        if errors:
            raise HTTPException(422, detail={
                "message": "ფაილში შეცდომები ან ურთიერთგამომრიცხავი მონაცემებია. არაფერი შეცვლილა.",
                "errors": errors,
            })
        if not plan:
            raise HTTPException(400, "ფაილში დასამატებელი ან გასაახლებელი მონაცემები ვერ მოიძებნა.")

        operations, stock_updates, new_count, update_count, skipped_count = [], [], 0, 0, 0
        touched_ids = []
        activity_events = []
        for item in plan:
            row, match = item["row"], item["match"]
            if new_only and match:
                skipped_count += 1
                continue
            product_data = {field: value for field, value in row.items() if field not in ("_row", "_category_inferred")}
            stock_amount = product_data.pop("stock", None) if selected_warehouse_id else None
            if match:
                category_input = None if row.get("_category_inferred") else product_data.get("category")
                product_data["category"], category_id = await resolve_product_category(
                    product_data.get("name") or match.get("name", ""), owner_id, category_input,
                )
                product_data["category_id"] = category_id
                product_data.update(complete_product_media(product_data, match))
                update_doc = {}
                # Without warehouses the quantity lives on the product itself.
                if add_stock and not selected_warehouse_id and "stock" in product_data:
                    update_doc["$inc"] = {"stock": int(product_data.pop("stock"))}
                if product_data:
                    update_doc["$set"] = product_data
                product_filter = {"id": match["id"], "supplier_id": owner_id}
                if not selected_warehouse_id and not add_stock and "stock" in product_data:
                    product_filter["$or"] = [
                        {"reserved_stock": {"$exists": False}},
                        {"reserved_stock": {"$lte": int(product_data["stock"])}},
                    ]
                operations.append(UpdateOne(product_filter, update_doc))
                product_id = match["id"]
                update_count += 1
            else:
                if selected_warehouse_id:
                    product_data["stock"] = stock_amount or 0
                product_data = ProductIn.model_validate(product_data).model_dump()
                category_input = None if row.get("_category_inferred") else product_data.get("category")
                product_data["category"], category_id = await resolve_product_category(
                    product_data.get("name", ""), owner_id, category_input,
                )
                product_data["category_id"] = category_id
                product_data.update(complete_product_media(product_data))
                product_data["city"] = product_data.get("city") or user.get("city", "")
                product_id = str(uuid.uuid4())
                doc = {
                    "id": product_id, "supplier_id": owner_id,
                    "supplier_name": user.get("business_name", ""),
                    **product_data, "created_at": now_iso(),
                }
                if selected_warehouse_id:
                    doc["warehouse_id"] = selected_warehouse_id
                operations.append(UpdateOne(
                    {"id": product_id, "supplier_id": owner_id},
                    {"$setOnInsert": doc}, upsert=True,
                ))
                new_count += 1
            touched_ids.append(product_id)
            activity_events.append((product_id, "product_updated" if match else "product_created"))
            if stock_amount is not None:
                stock_updates.append((product_id, int(stock_amount), match is not None))

        if not operations:
            return {
                "status": "success", "added": 0, "updated": 0, "skipped": skipped_count,
                "duplicates": duplicate_count, "processed_count": 0, "stock_mode": stock_mode,
                "message": f"ახალი პროდუქტი ვერ მოიძებნა. გამოტოვებულია {skipped_count} არსებული პროდუქტი.",
            }

        async with await client.start_session() as session:
            async with session.start_transaction():
                result = await db.products.bulk_write(operations, ordered=True, session=session)
                if result.matched_count != update_count:
                    raise HTTPException(409, "Physical stock cannot be lower than reserved stock.")
                for product_id, stock_amount, is_existing in stock_updates:
                    stock_filter = {"supplier_id": owner_id, "product_id": product_id,
                                    "warehouse_id": selected_warehouse_id}
                    if add_stock and is_existing:
                        await db.warehouse_inventory.update_one(
                            stock_filter,
                            {"$inc": {"stock": stock_amount}, "$set": {"updated_at": now_iso()},
                             "$setOnInsert": {"id": str(uuid.uuid4()), **stock_filter}},
                            upsert=True, session=session,
                        )
                    else:
                        await set_physical_stock(owner_id, product_id, selected_warehouse_id, stock_amount, session)
                for product_id, action in activity_events:
                    await record_account_activity(owner_id, action, user["id"], product_id, session=session)

        product_images.schedule(db, touched_ids)
        return {
            "status": "success", "added": new_count, "updated": update_count, "skipped": skipped_count,
            "duplicates": duplicate_count, "processed_count": new_count + update_count,
            "stock_mode": stock_mode,
            "message": (
                f"დაემატა {new_count} ახალი პროდუქტი, გამოტოვებულია {skipped_count} არსებული პროდუქტი."
                if new_only else
                f"წარმატებით განახლდა {update_count} არსებული პროდუქტი, დაემატა {new_count} ახალი პროდუქტი."
            ),
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Product import transaction failed")
        raise HTTPException(500, "მონაცემების შენახვა ვერ მოხერხდა. არაფერი შეცვლილა; გთხოვთ, სცადოთ ხელახლა.")


app.include_router(api, prefix="/api", tags=["api"])
