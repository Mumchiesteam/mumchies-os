"""Operator-created Shopify orders; prepaid drafts never enter courier queues unpaid."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app.core.config import settings
from app.services.shopify import ShopifyService

router = APIRouter(prefix="/manual-orders", tags=["manual-orders"])
MONEY = "totalPriceSet { shopMoney { amount currencyCode } } totalTaxSet { shopMoney { amount currencyCode } }"


def authorize(request: Request):
    if settings.auth_enabled and getattr(getattr(request.state, "auth_user", None), "role", None) not in {"owner", "admin"}:
        raise HTTPException(403, "Manual orders require owner or admin access.")


class Item(BaseModel):
    variant_id: str = Field(pattern=r"^gid://shopify/ProductVariant/[0-9]+$")
    quantity: int = Field(ge=1, le=100)


class OrderInput(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    email: str = Field(pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$", max_length=254)
    phone: str = Field(pattern=r"^(\+91)?[6-9][0-9]{9}$")
    address1: str = Field(min_length=5, max_length=200)
    address2: str = Field(default="", max_length=200)
    city: str = Field(min_length=2, max_length=100)
    state: str = Field(min_length=2, max_length=100)
    pincode: str = Field(pattern=r"^[1-9][0-9]{5}$")
    items: list[Item] = Field(min_length=1, max_length=30)
    shipping: Decimal = Field(ge=0, le=5000, decimal_places=2)
    payment: Literal["cod", "prepaid"]

    @field_validator("name", "address1", "address2", "city", "state", "email", "phone", "pincode", mode="before")
    @classmethod
    def trim(cls, v):
        return v.strip() if isinstance(v, str) else v


class CreateInput(OrderInput):
    request_id: UUID
    expected_total: Decimal = Field(gt=0, decimal_places=2)


def draft_input(payload: OrderInput, reference: str | None = None):
    first, _, last = payload.name.partition(" ")
    address = {"firstName": first, "lastName": last, "address1": payload.address1,
               "address2": payload.address2, "city": payload.city, "province": payload.state,
               "zip": payload.pincode, "countryCode": "IN",
               "phone": payload.phone if payload.phone.startswith("+") else "+91" + payload.phone}
    tags = ["OS_MANUAL_ORDER", "OS_MANUAL_COD" if payload.payment == "cod" else "OS_MANUAL_PREPAID"]
    if reference:
        tags.append(reference)
    return {"email": payload.email, "phone": address["phone"], "shippingAddress": address, "billingAddress": address,
            "lineItems": [{"variantId": i.variant_id, "quantity": i.quantity} for i in payload.items],
            "shippingLine": {"title": "Manual order shipping", "priceWithCurrency": {"amount": str(payload.shipping), "currencyCode": "INR"}},
            "tags": tags, "presentmentCurrencyCode": "INR"}


@contextmanager
def db():
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(settings.data_dir / "manual_orders.sqlite3", timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS manual_order_requests (
        reference TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, payment TEXT NOT NULL,
        state TEXT NOT NULL, draft_id TEXT, total TEXT NOT NULL, link_id TEXT, link_url TEXT,
        order_id TEXT, order_name TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""")
    try:
        with con:
            yield con
    finally:
        con.close()


def get(reference):
    with db() as con:
        row = con.execute("SELECT * FROM manual_order_requests WHERE reference=?", (reference,)).fetchone()
    return dict(row) if row else None


def update(reference, **fields):
    with db() as con:
        con.execute("UPDATE manual_order_requests SET " + ", ".join(k + "=?" for k in fields) + " WHERE reference=?", (*fields.values(), reference))


def claim(reference, fingerprint, payment, total):
    with db() as con:
        cursor = con.execute("INSERT OR IGNORE INTO manual_order_requests(reference,fingerprint,payment,state,total) VALUES (?,?,?,'creating',?)",
                             (reference, fingerprint, payment, str(total)))
    return cursor.rowcount == 1


def begin(reference, old, new):
    with db() as con:
        cursor = con.execute("UPDATE manual_order_requests SET state=? WHERE reference=? AND state=?", (new, reference, old))
    return cursor.rowcount == 1


def public(row):
    return {k: row[k] for k in ("reference", "payment", "state", "total", "link_url", "order_id", "order_name", "created_at")}


def razorpay_configured():
    return bool(os.getenv("RAZORPAY_KEY_ID", "").startswith("rzp_live_") and os.getenv("RAZORPAY_KEY_SECRET"))


async def gateway(method, path, **kwargs):
    if not razorpay_configured():
        raise HTTPException(503, "Live Razorpay credentials are not configured.")
    try:
        async with httpx.AsyncClient(timeout=20, auth=(os.environ["RAZORPAY_KEY_ID"], os.environ["RAZORPAY_KEY_SECRET"])) as client:
            response = await client.request(method, "https://api.razorpay.com/v1/" + path, **kwargs)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Razorpay request failed. Check the gateway dashboard before retrying.") from exc


async def shopify(query, variables):
    try:
        return await ShopifyService().graphql(query, variables)
    except Exception as exc:
        raise HTTPException(502, "Shopify request failed. Check permissions and, for writes, reconcile the request before retrying.") from exc


def unwrap(data, key, result):
    block = data.get(key) or {}
    if block.get("userErrors") or not block.get(result):
        raise HTTPException(422, "Shopify rejected this order operation. Check product availability, customer address and permissions.")
    return block[result]


def money(data):
    val = data["totalPriceSet"]["shopMoney"]
    if val["currencyCode"] != "INR":
        raise HTTPException(409, "Only INR orders are supported.")
    return Decimal(val["amount"])


async def quote(payload):
    ids = [i.variant_id for i in payload.items]
    if len(set(ids)) != len(ids):
        raise HTTPException(422, "Combine duplicate products into one line.")
    result = await shopify("""query($ids:[ID!]!){nodes(ids:$ids){... on ProductVariant{
        id inventoryQuantity inventoryPolicy inventoryItem { tracked } product { status } }}}""", {"ids": ids})
    nodes = {v["id"]: v for v in result.get("nodes", []) if v and v.get("id")}
    for item in payload.items:
        v = nodes.get(item.variant_id)
        if not v or v["product"]["status"] != "ACTIVE":
            raise HTTPException(422, "A selected product is not active.")
        if v["inventoryItem"]["tracked"] and (v.get("inventoryQuantity") or 0) < item.quantity:
            raise HTTPException(422, "Insufficient available product inventory.")
    raw = await shopify("mutation($input:DraftOrderInput!){draftOrderCalculate(input:$input){calculatedDraftOrder{" + MONEY + "} userErrors{field message}}}", {"input": draft_input(payload)})
    return unwrap(raw, "draftOrderCalculate", "calculatedDraftOrder")


@router.get("/config")
async def config(request: Request):
    authorize(request)
    try:
        scopes = await ShopifyService().granted_access_scopes()
    except Exception as exc:
        raise HTTPException(502, "Unable to verify Shopify permissions.") from exc
    required = {"write_draft_orders", "read_products"}
    return {"razorpay": razorpay_configured(), "missing_scopes": sorted(required - scopes)}


@router.get("/products")
async def products(request: Request, q: str = ""):
    authorize(request)
    if len(q.strip()) < 2 or len(q) > 80:
        return []
    terms = re.findall(r"[^\W_]+", q, flags=re.UNICODE)
    if not terms:
        return []
    search_query = "status:active AND " + " AND ".join(f"title:{term}*" for term in terms)
    data = await shopify("""query($q:String!){products(first:20,query:$q){nodes{
      title variants(first:30){nodes{id title sku price inventoryQuantity}}}}}""", {"q": search_query})
    return [{"id": v["id"], "name": p["title"] + (" / " + v["title"] if v["title"] != "Default Title" else ""),
             "sku": v["sku"], "price": v["price"], "stock": v["inventoryQuantity"]}
            for p in data["products"]["nodes"] for v in p["variants"]["nodes"]]


@router.post("/quote")
async def preview(payload: OrderInput, request: Request):
    authorize(request)
    val = await quote(payload)
    return {"total": str(money(val)), "tax": val["totalTaxSet"]["shopMoney"]["amount"]}


@router.get("")
async def recent(request: Request):
    authorize(request)
    with db() as con:
        return [public(dict(r)) for r in con.execute("SELECT * FROM manual_order_requests ORDER BY created_at DESC LIMIT 50")]


async def finish(reference, row, *, paid):
    # One completion of a particular draft. Ambiguous responses stay locked for reconciliation.
    if not begin(reference, row["state"], "completing"):
        raise HTTPException(409, "Order completion is already in progress.")
    data = await shopify("""mutation($id:ID!,$pending:Boolean!){draftOrderComplete(id:$id,paymentPending:$pending){
        draftOrder{order{id name displayFinancialStatus}} userErrors{field message}}}""",
        {"id": row["draft_id"], "pending": not paid})
    order = unwrap(data, "draftOrderComplete", "draftOrder").get("order")
    if not order or order.get("displayFinancialStatus") != ("PAID" if paid else "PENDING"):
        raise HTTPException(409, "Shopify completion needs reconciliation.")
    update(reference, state="created", order_id=order["id"], order_name=order["name"])
    ShopifyService._orders_cache.clear()
    return public(get(reference))


@router.post("")
async def create(payload: CreateInput, request: Request):
    authorize(request)
    reference = "OS-" + payload.request_id.hex
    fingerprint = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    existing = get(reference)
    if existing:
        if existing["fingerprint"] != fingerprint:
            raise HTTPException(409, "Request ID already used for different order data.")
        return public(existing)
    if payload.payment == "prepaid" and not razorpay_configured():
        raise HTTPException(503, "Razorpay is not configured. No draft or order was created.")
    calculated = await quote(payload)
    if money(calculated) != payload.expected_total:
        raise HTTPException(409, "Order total changed. Recalculate and review before creating.")
    if not claim(reference, fingerprint, payload.payment, payload.expected_total):
        raise HTTPException(409, "Request already submitted. Check recent manual orders.")
    draft_payload = draft_input(payload, reference)
    # Hold inventory while the payment link is valid, with a modest verification buffer.
    if payload.payment == "prepaid":
        draft_payload["reserveInventoryUntil"] = (datetime.now(timezone.utc) + timedelta(hours=25)).isoformat()
    data = await shopify("mutation($input:DraftOrderInput!){draftOrderCreate(input:$input){draftOrder{id " + MONEY + "} userErrors{field message}}}", {"input": draft_payload})
    draft = unwrap(data, "draftOrderCreate", "draftOrder")
    update(reference, draft_id=draft["id"], state="draft")
    if money(draft) != payload.expected_total:
        update(reference, state="price_mismatch")
        raise HTTPException(409, "Draft total changed. Draft retained for manual reconciliation; no payment requested.")
    if payload.payment == "cod":
        return await finish(reference, get(reference), paid=False)
    if not begin(reference, "draft", "creating_link"):
        raise HTTPException(409, "Payment link already being created.")
    link = await gateway("POST", "payment_links", json={
        "amount": int(payload.expected_total * 100), "currency": "INR", "accept_partial": False,
        "reference_id": reference, "description": "Mumchies order " + reference,
        "expire_by": int((datetime.now(timezone.utc) + timedelta(hours=24)).timestamp()),
        "notify": {"sms": False, "email": False}, "reminder_enable": False,
    })
    if not link.get("id") or not str(link.get("short_url", "")).startswith("https://"):
        raise HTTPException(502, "Payment link needs gateway reconciliation.")
    update(reference, state="awaiting_payment", link_id=link["id"], link_url=link["short_url"])
    return public(get(reference))


@router.post("/{reference}/verify")
async def verify(reference: str, request: Request):
    authorize(request)
    row = get(reference)
    if not row:
        raise HTTPException(404, "Manual order request not found.")
    if row["state"] == "created":
        return public(row)
    if row["state"] != "awaiting_payment":
        raise HTTPException(409, "Request needs manual reconciliation; do not recreate it.")
    link = await gateway("GET", "payment_links/" + row["link_id"])
    amount = int(Decimal(row["total"]) * 100)
    if link.get("status") != "paid":
        return public(row)
    if (link.get("id") != row["link_id"] or link.get("reference_id") != reference
            or link.get("currency") != "INR" or link.get("amount") != amount or link.get("amount_paid") != amount):
        raise HTTPException(409, "Payment amount or reference mismatch. Do not dispatch.")
    if datetime.now(timezone.utc) >= datetime.fromisoformat(row["created_at"]).replace(tzinfo=timezone.utc) + timedelta(hours=25):
        raise HTTPException(409, "Inventory reservation may have expired. Reconcile the paid draft before completing.")
    draft = (await shopify("query($id:ID!){draftOrder(id:$id){id status " + MONEY + "}}", {"id": row["draft_id"]})).get("draftOrder")
    if not draft or draft.get("status") == "COMPLETED" or money(draft) != Decimal(row["total"]):
        raise HTTPException(409, "Paid draft differs from payment. Reconcile before completing.")
    return await finish(reference, row, paid=True)
