"""Off-mode setup: exchange Zoho self-client codes without exposing credentials."""
import base64
import hashlib
import json
import logging
import os
from datetime import datetime, timezone

import httpx
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.customer_support import SupportState

log = logging.getLogger(__name__)
PREFIX = "zoho_credential_"
CHUNKS = 8
WIDTH = 240
REGIONS = {"in", "com", "eu", "com.au", "jp", "ae", "sa"}

def cipher():
    # The key stays in Render; only authenticated ciphertext lives in Postgres.
    secret = os.environ["SUPPORT_ZOHO_CLIENT_SECRET"].encode()
    if len(secret) < 16:
        raise ValueError("invalid client secret")
    key = HKDF(algorithm=hashes.SHA256(), length=32,
               salt=b"mumchies-support-zoho-v1", info=b"oauth-storage").derive(secret)
    return Fernet(base64.urlsafe_b64encode(key))

def store_credentials(refresh, account_id, inbox_id):
    raw = json.dumps({"refresh": refresh, "account": account_id,
                      "inbox": inbox_id, "mailbox": os.environ["SUPPORT_ZOHO_ADDRESS"],
                      "region": os.getenv("SUPPORT_ZOHO_REGION", "in"),
                      "client_id": os.environ["SUPPORT_ZOHO_CLIENT_ID"]},
                     separators=(",", ":")).encode()
    encrypted = cipher().encrypt(raw).decode("ascii")
    chunks = [encrypted[i:i+WIDTH] for i in range(0, len(encrypted), WIDTH)]
    if len(chunks) > CHUNKS:
        raise ValueError("credential too large")
    with SessionLocal() as db:
        for i in range(CHUNKS):
            key = PREFIX + str(i)
            row = db.get(SupportState, key)
            if i < len(chunks):
                if row:
                    row.value = chunks[i]
                    row.updated_at = datetime.now(timezone.utc)
                else:
                    db.add(SupportState(key=key, value=chunks[i], updated_at=datetime.now(timezone.utc)))
            elif row:
                db.delete(row)
        db.commit()

def load_credentials():
    with SessionLocal() as db:
        chunks = [db.get(SupportState, PREFIX + str(i)) for i in range(CHUNKS)]
        if not any(chunks):
            return False
        encrypted = "".join(row.value for row in chunks if row is not None)
    data = json.loads(cipher().decrypt(encrypted.encode("ascii")))
    if (data["mailbox"].casefold() != os.environ["SUPPORT_ZOHO_ADDRESS"].casefold()
        or data["region"] != os.getenv("SUPPORT_ZOHO_REGION", "in")
        or data["client_id"] != os.environ["SUPPORT_ZOHO_CLIENT_ID"]):
        raise ValueError("credential identity changed")
    if not data["account"].isdigit() or not data["inbox"].isdigit() or not data["refresh"]:
        raise ValueError("invalid stored credential")
    for key, value in (("REFRESH_TOKEN", data["refresh"]), ("ACCOUNT_ID", data["account"]), ("INBOX_ID", data["inbox"])):
        os.environ["SUPPORT_ZOHO_" + key] = value
    return True

async def exchange_and_discover(code):
    region = os.getenv("SUPPORT_ZOHO_REGION", "in")
    if region not in REGIONS:
        raise ValueError("invalid region")
    mailbox = os.environ["SUPPORT_ZOHO_ADDRESS"].casefold()
    if mailbox != "wecare@mumchies.com":
        raise ValueError("unexpected mailbox")
    secret = os.environ["SUPPORT_ZOHO_CLIENT_SECRET"]
    client_id = os.environ["SUPPORT_ZOHO_CLIENT_ID"]
    if not client_id or not secret:
        raise ValueError("missing client credentials")
    cipher()  # Validate local storage before consuming the one-time code.
    token_url = f"https://accounts.zoho.{region}/oauth/v2/token"
    base = f"https://mail.zoho.{region}/api"
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        response = await client.post(token_url, data={"grant_type": "authorization_code", "code": code,
                                                     "client_id": client_id, "client_secret": secret})
        response.raise_for_status()
        tokens = response.json()
        refresh = tokens.get("refresh_token")
        if not isinstance(refresh, str) or not refresh or not tokens.get("access_token"):
            raise ValueError("authorization rejected")
        # Independently verify that the refresh token works before saving.
        response = await client.post(token_url, data={"grant_type":"refresh_token", "refresh_token":refresh,
                                                     "client_id":client_id, "client_secret":secret})
        response.raise_for_status()
        access = response.json().get("access_token")
        if not access:
            raise ValueError("refresh rejected")
        async def get(path, params=None):
            response = await client.get(base + path, params=params, headers={
                "Authorization": "Zoho-oauthtoken " + access, "Accept":"application/json"})
            response.raise_for_status()
            result = response.json()
            if int(result.get("status", {}).get("code", 0)) != 200 or not isinstance(result.get("data"), list):
                raise ValueError("invalid Zoho API response")
            return result["data"]
        accounts = await get("/accounts")
        ids = [str(row.get("accountId","")) for row in accounts
               if str(row.get("primaryEmailAddress","")).casefold() == mailbox]
        if len(ids) != 1 or not ids[0].isdigit():
            raise ValueError("mailbox mismatch")
        account = ids[0]
        folders = await get(f"/accounts/{account}/folders")
        ids = [str(row.get("folderId","")) for row in folders
               if str(row.get("folderName","")).casefold() == "inbox"]
        if len(ids) != 1 or not ids[0].isdigit():
            raise ValueError("inbox mismatch")
        inbox = ids[0]
        # Check read scope using metadata only; no message bodies are fetched or logged.
        await get(f"/accounts/{account}/messages/view", {"folderId":inbox,"start":1,"limit":1})
        return refresh, account, inbox

async def off_setup(get_state, set_state, claim, shopify, query):
    if os.getenv("SUPPORT_MODE","off").lower() != "off":
        raise RuntimeError("setup requires off mode")
    # No query strings, token bodies, customer data, or exceptions are logged.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    check = os.getenv("SUPPORT_SETUP_CHECK","")
    if check == "1" and not get_state("setup_shopify"):
        try:
            with SessionLocal() as db:
                db.execute(select(SupportState.key).limit(1)).all()
            log.info("support_setup_database_ok")
            data = await shopify.graphql(query, {"query":"created_at:>=" + datetime.now(timezone.utc).date().isoformat()})
            if not isinstance((data.get("orders") or {}).get("nodes"), list):
                raise ValueError("order access unavailable")
            set_state("setup_shopify", "ok")
            log.info("support_setup_shopify_ok")
        except Exception:
            set_state("setup_shopify", "failed")
            log.warning("support_setup_shopify_failed")
    code = os.getenv("SUPPORT_ZOHO_AUTH_CODE","").strip()
    if not code:
        return
    if get_state("setup_zoho") == "ok":
        log.info("support_setup_zoho_already_authorized")
        return
    fingerprint = "setup_zoho_code_" + hashlib.sha256(code.encode()).hexdigest()[:32]
    if not claim(fingerprint):
        return
    try:
        refresh, account, inbox = await exchange_and_discover(code)
        store_credentials(refresh, account, inbox)
        if not load_credentials():
            raise ValueError("credential storage failed")
        set_state("setup_zoho", "ok")
        log.info("support_setup_zoho_ok")
    except Exception:
        set_state("setup_zoho", "failed")
        log.warning("support_setup_zoho_failed_generate_fresh_code")
