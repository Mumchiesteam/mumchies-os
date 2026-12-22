import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import hmac
import logging
import os
import time

from app.api.router import api_router
from app.api.routes.dashboard import _dashboard_key, _dashboard_refresh_tasks, _period, _start_dashboard_refresh
from app.api.routes.analytics import _analytics_tasks, _key as _analytics_key, start_analytics_refresh
from app.api.routes.orders import _start_reconciliation_refresh
from app.core.auth import read_session
from app.core.config import settings
from app.db.session import SessionLocal
from app.models.user import User
from app.services.order_read_models import cache_orders
from app.services.shopify import ShopifyService
from app.services.shipment_poller import tracking_poller_loop
from app.services.ndr_tracking import ndr_tracking_poller_loop
from app.services.runtime_metrics import active_background_jobs, background_job, event_loop_watchdog, rss_mb
from app.services.reliability_state import recover_interrupted_address_syncs
from sqlalchemy import select

app = FastAPI(title=settings.app_name, version=settings.app_version)
app.state.session_factory = SessionLocal
logging.getLogger(__name__).info(
    "NDR mode: github_import (ingestion enabled: %s)",
    bool(settings.ndr_ingest_token),
)


@app.middleware("http")
async def require_authentication(request: Request, call_next):
    request_started = time.perf_counter()
    auth_started = time.perf_counter()
    public_paths = {"/health", f"{settings.api_v1_prefix}/auth/login", f"{settings.api_v1_prefix}/auth/logout"}
    signed_provider_webhook = request.method == "POST" and request.url.path.startswith(f"{settings.api_v1_prefix}/couriers/webhooks/")
    signed_ndr_import = request.method == "POST" and request.url.path == f"{settings.api_v1_prefix}/ndr/import"
    if not settings.auth_enabled or request.method == "OPTIONS" or request.url.path in public_paths or signed_provider_webhook or signed_ndr_import:
        response = await call_next(request)
        prior = response.headers.get("Server-Timing")
        total = f"request_total;dur={(time.perf_counter() - request_started) * 1000:.2f}"
        response.headers["Server-Timing"] = f"{prior}, {total}" if prior else total
        logging.getLogger(__name__).info("request_complete path=%s method=%s total_ms=%.2f rss_mb=%s", request.url.path, request.method, (time.perf_counter() - request_started) * 1000, rss_mb())
        return response
    if not settings.auth_session_secret:
        return JSONResponse(status_code=503, content={"detail": "Authentication is not configured."})
    session = read_session(
        request.cookies.get(settings.auth_cookie_name, ""),
        settings.auth_session_secret,
    )
    if session is None:
        response = JSONResponse(status_code=401, content={"detail": "Authentication required."})
        response.delete_cookie(settings.auth_cookie_name, path="/")
        return response
    session_ms = (time.perf_counter() - auth_started) * 1000
    auth_db_started = time.perf_counter()
    def load_user() -> User | None:
        with request.app.state.session_factory() as db:
            value = db.scalar(select(User).where(User.username == session.username))
            if value is not None:
                db.expunge(value)
            return value
    user = await asyncio.to_thread(load_user)
    if user is None or not user.is_active:
        response = JSONResponse(status_code=401, content={"detail": "Authentication required."})
        response.delete_cookie(settings.auth_cookie_name, path="/")
        return response
    auth_db_ms = (time.perf_counter() - auth_db_started) * 1000
    if request.method not in {"GET", "HEAD"} and not hmac.compare_digest(
        request.headers.get("X-CSRF-Token", ""),
        session.csrf_token,
    ):
        return JSONResponse(status_code=403, content={"detail": "Invalid CSRF token."})
    request.state.auth_username = session.username
    request.state.auth_user = user
    request.state.csrf_token = session.csrf_token
    response = await call_next(request)
    prior = response.headers.get("Server-Timing")
    total_ms = (time.perf_counter() - request_started) * 1000
    timings = f"auth_session;dur={session_ms:.2f}, auth_db;dur={auth_db_ms:.2f}, request_total;dur={total_ms:.2f}"
    response.headers["Server-Timing"] = f"{prior}, {timings}" if prior else timings
    if request.url.path.endswith(("/address/save-verify", "/book")):
        logging.getLogger(__name__).info(
            "interactive_request path=%s auth_session_ms=%.2f auth_db_ms=%.2f total_ms=%.2f",
            request.url.path, session_ms, auth_db_ms, total_ms,
        )
    logging.getLogger(__name__).info("request_complete path=%s method=%s total_ms=%.2f rss_mb=%s", request.url.path, request.method, total_ms, rss_mb())
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["*"],
    allow_credentials=True,
)
app.include_router(api_router, prefix=settings.api_v1_prefix)


@app.on_event("startup")
async def warm_management_report_snapshots() -> None:
    """Refresh persisted report snapshots without delaying service readiness."""
    async def warm_sequentially() -> None:
        # Give interactive traffic priority after a cold start. Heavy provider
        # reads are intentionally staggered rather than launched together.
        await asyncio.sleep(15)
        # Populate the local canonical read model once per deploy. Dispatch/NDR reads
        # never call Shopify themselves.
        try:
            async with background_job("order_read_model_backfill", heavy=True):
                service = ShopifyService()
                now = datetime.now(timezone.utc)
                geo = {}
                async for page in service.iter_orders_created_between(now - timedelta(days=90), now):
                    def persist_page(rows=page) -> None:
                        with SessionLocal() as db:
                            cache_orders(db, rows)
                    await asyncio.to_thread(persist_page)
                    for item in page:
                        addr = item.shipping_address
                        if addr and len(geo)<12000 and item.payment_type in ("cod","partial_cod","prepaid"):
                            geo[item.order_id] = (_locations(addr.pincode,addr.city,addr.state),
                                "prepaid" if item.payment_type=="prepaid" else "cod",str(item.customer_id or ""))
                asyncio.create_task(_refresh_advice(geo))
        except Exception:
            logging.getLogger(__name__).exception("Canonical order read-model warmup failed.")
        start_at, end_at, label = _period("today", None, None)
        key = _dashboard_key("today", start_at, end_at)
        _start_dashboard_refresh(key, "today", start_at, end_at, label)
        task = _dashboard_refresh_tasks.get(key)
        if task:
            await task
        await asyncio.sleep(30)
        analytics_start, analytics_end, analytics_label = _period("last_30_days", None, None)
        analytics_key = _analytics_key("last_30_days", analytics_start, analytics_end, "all", "all")
        start_analytics_refresh(analytics_key, analytics_start, analytics_end, "last_30_days", analytics_label)
        analytics_task = _analytics_tasks.get(analytics_key)
        if analytics_task:
            await analytics_task
        await asyncio.sleep(30)
        _start_reconciliation_refresh()
        app.state.background_warmup_complete.set()

    app.state.background_warmup_complete = asyncio.Event()
    asyncio.create_task(warm_sequentially())


@app.on_event("startup")
async def recover_address_sync_operations() -> None:
    """Retry only persisted address work after a restart; no job is silently forgotten."""
    async def recover() -> None:
        await app.state.background_warmup_complete.wait()
        from app.api.routes.orders import AddressPayload, _sync_saved_address
        with SessionLocal() as db:
            jobs = recover_interrupted_address_syncs(db)
        for order_id, revision, address in jobs:
            await _sync_saved_address(order_id, revision, AddressPayload(**address), "address-sync-recovery")
    asyncio.create_task(recover())


@app.on_event("startup")
async def start_shipment_tracking_poller() -> None:
    """Start one conservative GET-only tracking loop per backend process."""
    if settings.shipment_tracking_poller_enabled:
        async def deferred_poller() -> None:
            await app.state.background_warmup_complete.wait()
            await asyncio.sleep(30)
            await tracking_poller_loop(app.state.session_factory)
        app.state.shipment_tracking_poller_task = asyncio.create_task(deferred_poller())


@app.on_event("startup")
async def start_ndr_tracking_poller() -> None:
    """Track enrolled NDR AWBs independently of booking records."""
    if settings.ndr_tracking_poller_enabled:
        async def deferred_poller() -> None:
            await app.state.background_warmup_complete.wait()
            await asyncio.sleep(45)
            await ndr_tracking_poller_loop(app.state.session_factory)
        app.state.ndr_tracking_poller_task = asyncio.create_task(deferred_poller())


@app.on_event("startup")
async def start_runtime_watchdog() -> None:
    app.state.event_loop_watchdog_task = asyncio.create_task(event_loop_watchdog())


@app.get("/health", tags=["health"])
def health_check() -> dict:
    """Constant-time liveness only: no files, database, caches, or providers."""
    return {
        "status": "ok",
        "git_sha": os.getenv("RENDER_GIT_COMMIT") or os.getenv("GIT_SHA") or "unknown",
        "ndr_mode": "github_import",
        "ndr_import_enabled": bool(settings.ndr_ingest_token),
        "rss_mb": rss_mb(),
        "active_background_jobs": active_background_jobs(),
    }

# Courier advice uses a bounded snapshot, never the booking path.
from collections import defaultdict
from math import isfinite

_advice = {}


def _norm(value):
    return " ".join(str(value or "").lower().split())


def _locations(pin, city, state):
    state, city = _norm(state), _norm(city)
    return (_norm(pin), (state, city) if city and state else None, state)


def _rank(index, places, payment, choices, customer, order_id):
    for scope, place in zip(("pincode", "city", "state"), places):
        if not place:
            continue
        groups = []
        for choice in choices:
            rows = [r for r in index.get((scope, place, payment, choice), ())
                    if r[0] != order_id]
            if len(rows) < 10 or sum(r[1] for r in rows) < 5:
                break
            groups.append(rows)
        if len(groups) != len(choices) or len(groups) < 2:
            continue

        def mean(rows, col):
            known = [r for r in rows if r[col] is not None]
            if len(known) < 5:
                return None
            return sum(r[1]*r[col] for r in known)/sum(r[1] for r in known)

        scores = []
        for rows in groups:
            # Shrink small samples toward the common delivery baseline.
            success = (sum(r[1]*r[2] for r in rows)+4)/(sum(r[1] for r in rows)+5)
            prior = [r for r in index.get(("customer", customer, payment, rows[0][8]), ())
                     if r[0] != order_id] if customer else []
            scores.append(success + .025*sum(r[1]*(2*r[2]-1) for r in prior)/(1+sum(r[1] for r in prior)))
        # Only compare auxiliary signals with comparable coverage.
        for col, weight, cap in [(3,.05,1),(4,.04,1),(5,-.004,10),(6,-.0003,200)]:
            values = [mean(rows,col) for rows in groups]
            if None not in values:
                for i,v in enumerate(values):
                    scores[i] += weight*min(cap,v)
        a,b = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)[:2]
        if scores[a]-scores[b] < .025:
            return None
        rows = groups[a]
        return dict(choice=choices[a], scope=scope, delivered=sum(r[2] for r in rows), count=len(rows))
    return None


def _build_advice(geo):
    from app.models.shiprocket import ShiprocketShipment as S
    from app.models.shipment_event import ShipmentEvent as E
    from app.models.ndr import NDRCase
    result = defaultdict(list)
    ids = list(geo)
    now = datetime.now(timezone.utc)
    for start in range(0,len(ids),250):
        batch = ids[start:start+250]
        with SessionLocal() as db:
            scans = defaultdict(set)
            for oid,awb,status in db.execute(select(E.order_id,E.awb,E.normalized_status)
                                            .where(E.order_id.in_(batch)).distinct()):
                scans[oid,awb].add(status)
            cases = set(db.scalars(select(NDRCase.awb).where(NDRCase.order_id.in_(batch))))
            for s in db.scalars(select(S).where(S.order_id.in_(batch))):
                if not s.awb or not s.booked_at or not s.provider:
                    continue
                events = scans[s.order_id,s.awb] | {_norm(s.normalized_status),_norm(s.terminal_status)}
                ok = "delivered" in events or bool(s.delivered_at)
                returned = "rto_delivered" in events
                if ok == returned or (ok and any(e.startswith("rto") for e in events)):
                    continue
                age = (now-s.booked_at.replace(tzinfo=timezone.utc)).days
                if not 0 <= age <= 90:
                    continue
                places,payment,customer = geo[s.order_id]
                provider = _norm(s.provider)
                choice = provider + "/" + (_norm(s.courier_name) if provider=="shiprocket" else provider)
                ndr = "ndr" in events or s.awb in cases
                first = False if ndr or events & {"delivery_attempted","reattempt"} else (True if ok and "first_attempt_delivered" in events else None)
                days = (s.delivered_at-s.booked_at).total_seconds()/86400 if ok and s.delivered_at else None
                # Only reconciled amounts qualify. booking_freight is a quote.
                cost = getattr(s,"actual_forward_freight",None)
                if returned:
                    reverse = getattr(s,"actual_return_freight",None)
                    cost = cost+reverse if cost is not None and reverse is not None else None
                row = (s.order_id,2**(-age/60),int(ok),first,int(ok) if ndr else None,
                       days if days is not None and days>=0 else None,
                       float(cost) if cost is not None and isfinite(cost) and cost>=0 else None,customer,choice)
                for scope,place in zip(("pincode","city","state","customer"),(*places,customer)):
                    if place:
                        result[scope,place,payment,choice].append(row)
    return result


async def _refresh_advice(geo):
    global _advice
    while True:
        try:
            snapshot = await asyncio.to_thread(_build_advice,geo)
            _advice = snapshot
            logging.getLogger("uvicorn.error").info("Courier advice ready: %d groups",len(snapshot))
        except Exception:
            logging.getLogger(__name__).exception("Courier advice unavailable")
        await asyncio.sleep(21600)


@app.post(settings.api_v1_prefix + "/courier-advice")
def courier_advice(body: dict):
    choices = body.get("choices")
    if not isinstance(choices,list) or not 2 <= len(choices) <= 20 or not all(isinstance(c,str) and len(c)<=150 for c in choices):
        return None
    return _rank(_advice,_locations(body.get("pin"),body.get("city"),body.get("state")),
                 str(body.get("payment")),choices,str(body.get("customer") or ""),str(body.get("id")))


# Customer support runs only in the independent scheduled Render job.


# Temporary read-only, encrypted carrier label export. Remove after retrieval.
@app.on_event("startup")
async def temporary_shadowfax_label_export() -> None:
    raw_config = os.getenv("TEMP_SHADOWFAX_LABEL_EXPORT", "").strip()
    if not raw_config or raw_config == "disabled":
        return
    import base64
    import hashlib
    import json
    import re
    from pathlib import Path
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from app.services.courier_platform.shadowfax_http import ShadowfaxHTTPTransport
    log = logging.getLogger("uvicorn.error")

    def check(value, error):
        if not value:
            raise ValueError(error)

    async def run():
        await asyncio.sleep(3)
        batch = "invalid"
        try:
            cfg = json.loads(raw_config)
            batch = cfg["batch"]
            check(re.fullmatch(r"[a-z0-9]{8,32}", batch), "invalid_batch")
            expiry = datetime.fromisoformat(cfg["expires_at"])
            check(expiry.tzinfo is not None and datetime.now(timezone.utc) < expiry, "expired")
            rows = cfg["shipments"]
            check(len(rows) == 8 and len({r[0] for r in rows}) == 8 and len({r[1] for r in rows}) == 8, "invalid_shipments")
            check(all(len(r) == 3 and re.fullmatch(r"[0-9]{6}-R1-2212", r[0]) and
                      re.fullmatch(r"SF[0-9]{8,16}", r[1]) and str(r[2]).isdigit() for r in rows), "invalid_identity")
            public_key = serialization.load_der_public_key(base64.b64decode(cfg["public_key"], validate=True))
            check(isinstance(public_key, rsa.RSAPublicKey) and public_key.key_size >= 2048, "invalid_key")
            disk = Path("/var/data/mumchies")
            mounted = os.path.ismount(disk)
            if not mounted and Path("/proc/self/mountinfo").is_file():
                mounted = any(len(line.split()) > 4 and line.split()[4] == str(disk) for line in Path("/proc/self/mountinfo").read_text().splitlines())
            check(disk.is_dir() and mounted, "disk_not_mounted")
            marker = disk / (".sf-label-export-" + hashlib.sha256(raw_config.encode()).hexdigest()[:24])
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            token = settings.shadowfax_effective_token
            base = str(settings.shadowfax_base_url or "").rstrip("/")
            check(bool(token) and base == "https://dale.shadowfax.in/api", "not_production")
            transport = ShadowfaxHTTPTransport(token=token, base_url=base)
        except FileExistsError:
            log.warning("SF_LABEL_META %s already_claimed", batch)
            return
        except Exception as err:
            log.warning("SF_LABEL_META %s guard_failed %s", batch, type(err).__name__)
            return

        complete = 0
        async with background_job("temporary_shadowfax_label_export", heavy=True):
            for ref, awb, cod in rows:
                try:
                    check(datetime.now(timezone.utc) < expiry, "expired")
                    tracked = await transport.track_shipment({"awb": awb})
                    detail = tracked["provider_response"]["order_details"]
                    check(tracked["awb"] == awb and tracked["client_order_id"] == ref and
                          str(detail.get("payment_mode")).casefold() == "cod" and
                          float(detail.get("cod_amount")) == float(cod), "identity_mismatch")
                    # Official label generation endpoint for this AWB, not a booking or dispatch action.
                    try:
                        label_bytes, mime = await transport.generate_label(awb)
                    except Exception:
                        await asyncio.sleep(2)
                        label_bytes, mime = await transport.generate_label(awb)
                    check(mime in ("application/pdf", "image/png") and 100 < len(label_bytes) <= 3 * 1024 * 1024, "label_format_or_size")
                    aes = AESGCM.generate_key(bit_length=256)
                    nonce = os.urandom(12)
                    aad = (batch + "|" + awb).encode()
                    enc = AESGCM(aes).encrypt(nonce, label_bytes, aad)
                    wrapped = public_key.encrypt(aes, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
                    encoded = base64.b64encode(enc).decode("ascii")
                    # Only recipient-encrypted payload ever enters private application logs.
                    # The private decryption key is not on Render, in Git or in these logs.
                    chunks = [encoded[i:i+1800] for i in range(0, len(encoded), 1800)]
                    meta = {"awb": awb, "ref": ref, "mime": mime, "bytes": len(label_bytes),
                            "sha256": hashlib.sha256(label_bytes).hexdigest(), "count": len(chunks),
                            "key": base64.b64encode(wrapped).decode("ascii"), "nonce": base64.b64encode(nonce).decode("ascii")}
                    log.warning("SF_LABEL_META %s %s", batch, json.dumps(meta, separators=(",", ":")))
                    for index, piece in enumerate(chunks):
                        log.warning("SF_LABEL_DATA %s %s %d %s", batch, awb, index, piece)
                    complete += 1
                    del label_bytes, enc, encoded, chunks, aes
                except Exception as err:
                    log.warning("SF_LABEL_META %s %s", batch, json.dumps({"awb": awb, "error_type": type(err).__name__,
                        "http_status":getattr(err,"http_status",None)}, separators=(",", ":")))
                await asyncio.sleep(0.5)
        log.warning("SF_LABEL_META %s %s", batch, json.dumps({"finished": True, "complete": complete, "expected": len(rows)}))

    app.state.temporary_shadowfax_label_export_task = asyncio.create_task(run())
