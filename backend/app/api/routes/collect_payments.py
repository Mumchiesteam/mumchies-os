"""Standalone Razorpay payment links. No Shopify or courier mutations."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from app.core.config import settings
from app.api.routes.manual_orders import gateway, razorpay_configured

router = APIRouter(prefix="/collect-payments", tags=["collect-payments"])


def authorize(request: Request):
    if settings.auth_enabled and getattr(getattr(request.state, "auth_user", None), "role", None) not in {"owner", "admin"}:
        raise HTTPException(403, "Payment collection requires owner or admin access.")


class CollectionInput(BaseModel):
    request_id: UUID
    name: str = Field(min_length=2, max_length=100)
    phone: str = Field(pattern=r"^(\+91)?[6-9][0-9]{9}$")
    email: str = Field(default="", max_length=254)
    amount: Decimal = Field(ge=1, le=1000000, decimal_places=2)
    comments: str = Field(default="", max_length=240)

    @field_validator("name", "phone", "email", "comments", mode="before")
    @classmethod
    def trim(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("email")
    @classmethod
    def valid_email(cls, v):
        if v and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", v):
            raise ValueError("Invalid email address")
        return v

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, v):
        return v if v.startswith("+91") else "+91" + v


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db():
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(settings.data_dir / "standalone_payments.sqlite3", timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.execute("""CREATE TABLE IF NOT EXISTS collections (
            reference TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, duplicate_key TEXT NOT NULL,
            name TEXT NOT NULL, phone TEXT NOT NULL, email TEXT NOT NULL, comments TEXT NOT NULL,
            amount INTEGER NOT NULL, state TEXT NOT NULL, link_id TEXT UNIQUE, link_url TEXT,
            amount_paid INTEGER NOT NULL DEFAULT 0, payment_id TEXT, payment_at TEXT,
            checked_at TEXT, created_at TEXT NOT NULL
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS collections_duplicate ON collections(duplicate_key, state)")
        with con:
            yield con
    finally:
        con.close()


def get(reference):
    with db() as con:
        row = con.execute("SELECT * FROM collections WHERE reference=?", (reference,)).fetchone()
    return dict(row) if row else None


def public(row):
    return {k: v for k, v in dict(row).items() if k not in {"fingerprint", "duplicate_key"}}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def claim(payload):
    ref = "COL-" + payload.request_id.hex
    amount = int(payload.amount * 100)
    fields = dict(name=payload.name, phone=payload.phone, email=payload.email, comments=payload.comments, amount=amount)
    digest = fingerprint(fields)
    duplicate = fingerprint([payload.phone, amount, " ".join(payload.comments.casefold().split())])
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM collections WHERE reference=?", (ref,)).fetchone()
        if row:
            if row["fingerprint"] != digest:
                raise HTTPException(409, "Request ID already used for different payment details.")
            return dict(row), False
        row = con.execute("""SELECT * FROM collections WHERE duplicate_key=? AND
            (state IN ('creating','pending','partially_paid','review') OR
             (state='paid' AND created_at>=?)) ORDER BY created_at DESC LIMIT 1""",
            (duplicate, (datetime.now(timezone.utc)-timedelta(hours=24)).isoformat())).fetchone()
        if row:
            raise HTTPException(409, "Matching payment request already exists. Check payment history; use distinct comments for a genuinely separate collection.")
        con.execute("""INSERT INTO collections(reference,fingerprint,duplicate_key,name,phone,email,comments,amount,state,created_at)
            VALUES(?,?,?,?,?,?,?,?,'creating',?)""", (ref,digest,duplicate,payload.name,payload.phone,payload.email,payload.comments,amount,now()))
        return dict(con.execute("SELECT * FROM collections WHERE reference=?", (ref,)).fetchone()), True


def update(reference, link_id, link_url, state, amount_paid, payment_id=None, payment_at=None):
    with db() as con:
        # A stale concurrent check must not downgrade a confirmed captured payment.
        con.execute("""UPDATE collections SET link_id=?,link_url=?,state=?,amount_paid=?,payment_id=?,payment_at=?,checked_at=?
            WHERE reference=? AND (state!='paid' OR ? IN ('paid','review'))""",
            (link_id,link_url,state,amount_paid,payment_id,payment_at,now(),reference,state))
        return public(con.execute("SELECT * FROM collections WHERE reference=?", (reference,)).fetchone())


def apply_link(row, link):
    link_id = link.get("id")
    link_url = link.get("short_url", "")
    if (not isinstance(link_id, str) or not re.fullmatch(r"plink_[A-Za-z0-9]+", link_id)
            or (row["link_id"] and link_id != row["link_id"])
            or link.get("reference_id") != row["reference"] or link.get("currency") != "INR"
            or link.get("amount") != row["amount"]
            or not isinstance(link_url, str) or not re.fullmatch(r"https://(?:rzp\.io|razorpay\.me|pay\.razorpay\.com)/[^\s]+", link_url)):
        raise HTTPException(409, "Razorpay link details mismatch. Reconcile in Razorpay; do not create another link.")
    paid = link.get("amount_paid")
    if type(paid) is not int or not 0 <= paid <= row["amount"]:
        raise HTTPException(409, "Unexpected payment amount. Reconcile in Razorpay.")
    status = link.get("status")
    state = {"created":"pending", "partially_paid":"partially_paid", "expired":"expired", "cancelled":"cancelled"}.get(status, "review")
    pid = timestamp = None
    if status == "paid" and paid == row["amount"]:
        captured = [p for p in (link.get("payments") or []) if p.get("status") == "captured" and p.get("amount") == paid
                    and re.fullmatch(r"pay_[A-Za-z0-9]+", str(p.get("payment_id",""))) and type(p.get("created_at")) is int and p["created_at"] > 0]
        if len(captured) == 1:
            state = "paid"
            pid = captured[0]["payment_id"]
            timestamp = datetime.fromtimestamp(captured[0]["created_at"], timezone.utc).isoformat()
    if state in ("expired","cancelled") and paid:
        state = "review"
    return update(row["reference"], link_id, link_url, state, paid, pid, timestamp)


@router.get("/config")
async def config(request: Request):
    authorize(request)
    if not razorpay_configured():
        return {"connected": False}
    # Read-only credential check; do not return any payment/customer data.
    data = await gateway("GET", "payment_links", params={"count": 1})
    return {"connected": isinstance(data.get("payment_links"), list)}


@router.get("")
async def history(request: Request, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    authorize(request)
    with db() as con:
        rows = con.execute("SELECT * FROM collections ORDER BY created_at DESC, reference DESC LIMIT ? OFFSET ?", (limit,offset)).fetchall()
        return [public(row) for row in rows]


@router.post("")
async def create(payload: CollectionInput, request: Request):
    authorize(request)
    if not razorpay_configured():
        raise HTTPException(503, "Razorpay is not configured.")
    row, fresh = claim(payload)
    if not fresh:
        return public(row)
    customer = {"name": payload.name, "contact": payload.phone}
    if payload.email:
        customer["email"] = payload.email
    link = await gateway("POST", "payment_links", json={
        "amount": row["amount"], "currency": "INR", "accept_partial": False,
        "reference_id": row["reference"], "description": payload.comments or "Mumchies payment collection",
        "customer": customer, "notes": {"comments": payload.comments or "Standalone collection"},
        "notify": {"sms": False, "email": False}, "reminder_enable": False,
        "expire_by": int((datetime.now(timezone.utc) + timedelta(hours=24)).timestamp()),
    })
    return apply_link(row, link)


@router.post("/{reference}/verify")
async def verify(reference: str, request: Request):
    authorize(request)
    row = get(reference)
    if not row:
        raise HTTPException(404, "Payment request not found.")
    if row["link_id"]:
        link = await gateway("GET", "payment_links/" + row["link_id"])
    else:
        # Recover an ambiguous creation outcome by exact reference, never retry a POST.
        result = await gateway("GET", "payment_links", params={"reference_id": reference})
        matches = [link for link in result.get("payment_links", []) if link.get("reference_id") == reference]
        if len(matches) != 1:
            raise HTTPException(409, "Link not uniquely found. Check Razorpay dashboard before any new request.")
        link = matches[0]
    return apply_link(row, link)
