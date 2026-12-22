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


# TEMPORARY: operator-approved, courier-only recovery batch. Remove after verification.
@app.on_event("startup")
async def start_temporary_shadowfax_rebook() -> None:
    import hashlib
    import json
    import re
    from decimal import Decimal
    from pathlib import Path
    from app.repositories.shiprocket import get_shipment
    from app.services.courier_platform.shadowfax_http import ShadowfaxHTTPTransport
    from app.services.order_operations import OrderOperationsStore
    from app.services.shiprocket import ShiprocketService
    from app.services.reliability_state import current_address

    raw = os.getenv("TEMP_SHADOWFAX_REBOOK_BATCH", "").strip()
    if not raw or raw == "disabled":
        return
    logger = logging.getLogger("uvicorn.error")

    def check(condition, reason):
        if not condition:
            raise ValueError(reason)

    def valid_address(details):
        return (all(str(details.get(k) or "").strip() for k in
                    ("name", "contact", "address_line_1", "city", "state", "pincode"))
                and bool(re.fullmatch(r"[0-9]{6}", str(details.get("pincode"))))
                and 10 <= len(re.sub(r"\D", "", str(details.get("contact")))) <= 13)

    def address_fields(details):
        return {k: details.get(k) for k in
                ("name", "contact", "address_line_1", "address_line_2", "city", "state", "pincode")
                if details.get(k) not in (None, "")}

    def phone_tail(value):
        return re.sub(r"\D", "", str(value or ""))[-10:]

    def decimal(value):
        return Decimal(str(value))

    def safe_error(err):
        # Never put customer details, request bodies or provider response text in logs.
        return dict(error_type=type(err).__name__, http_status=getattr(err, "http_status", None),
                    uncertain=bool(getattr(err, "uncertain", False)),
                    reason=str(err) if isinstance(err, ValueError) and str(err).startswith("guard_") else None)

    async def run():
        # Wait for listener startup, then serialize against memory-intensive warmups.
        await asyncio.sleep(3)
        try:
            cfg = json.loads(raw)
            rows = cfg["orders"]
            expiry = datetime.fromisoformat(cfg["expires_at"])
            check(expiry.tzinfo is not None and datetime.now(timezone.utc) < expiry, "guard_expired")
            check(isinstance(rows, list) and len(rows) == 8, "guard_expected_eight")
            check(all(isinstance(x, list) and len(x) == 5 and
                      re.fullmatch(r"[0-9]{6}", str(x[0])) and
                      re.fullmatch(r"[0-9]{10,15}", str(x[1])) and
                      re.fullmatch(r"SF[0-9]{8,16}", str(x[2])) and
                      decimal(x[3]) > 0 and decimal(x[4]) > 0 for x in rows), "guard_invalid_batch")
            check(all(len({str(x[i]) for x in rows}) == 8 for i in (0, 1, 2)), "guard_nonunique")
            check(sum((decimal(x[3]) for x in rows), Decimal(0)) == decimal(cfg["expected_cod_total"]), "guard_total")
            suffix = cfg["suffix"]
            check(re.fullmatch(r"-R1-[A-Z0-9]{4,12}", suffix) is not None, "guard_reference_suffix")
            # The production disk survives a process restart. A batch can never be replayed there.
            disk = Path("/var/data/mumchies")
            mounted = os.path.ismount(disk)
            if not mounted and Path("/proc/self/mountinfo").is_file():
                mounted = any(len(line.split()) > 4 and line.split()[4] == str(disk)
                              for line in Path("/proc/self/mountinfo").read_text().splitlines())
            check(disk.is_dir() and mounted, "guard_persistent_disk_not_mounted")
            prior = {}
            prior_hash = cfg.get("resume_from")
            if prior_hash:
                check(re.fullmatch(r"[a-f0-9]{24}", prior_hash) is not None, "guard_invalid_prior_hash")
                prior_path = disk / (".sf-rebook-" + prior_hash + ".jsonl")
                check(prior_path.is_file(), "guard_prior_ledger_missing")
                previous = [json.loads(line) for line in prior_path.read_text().splitlines()]
                check(any(x.get("event") == "batch_finished" for x in previous), "guard_prior_batch_not_finished")
                attempts = [x for x in previous if x.get("event") == "create_attempt"]
                responses = [x for x in previous if x.get("event") == "create_response"]
                check(len(attempts) == len(responses) == 3 and
                      {x["order"] for x in attempts} == {x["order"] for x in responses},
                      "guard_prior_attempt_outcome_ambiguous")
                authorised = {str(x[0]): str(x[2]) for x in rows}
                for previous_response in responses:
                    number = previous_response["order"]
                    check(number in authorised and previous_response["ref"] == number + suffix and
                          re.fullmatch(r"SF[0-9]{8,16}", previous_response["awb"]) is not None and
                          previous_response["awb"] != authorised[number] and
                          bool(previous_response["provider_id"]), "guard_prior_response_invalid")
                    prior[number] = previous_response
                check(len(prior) == 3 and len({x["awb"] for x in prior.values()}) == 3, "guard_prior_duplicate_response")
            marker = disk / (".sf-rebook-" + hashlib.sha256(raw.encode()).hexdigest()[:24] + ".jsonl")
            try:
                fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                logger.warning("SF_TEMP_REBOOK batch_already_claimed; no outbound create attempted")
                return
        except Exception as err:
            logger.warning("SF_TEMP_REBOOK batch_guard_failed %s", json.dumps(safe_error(err)))
            return

        with os.fdopen(fd, "w", encoding="utf-8") as ledger:
            def record(event, **fields):
                entry = {"event": event, **fields}
                line = json.dumps(entry, sort_keys=True, default=str)
                ledger.write(line + "\n")
                ledger.flush()
                os.fsync(ledger.fileno())
                logger.warning("SF_TEMP_REBOOK %s", line)

            record("batch_claimed", count=len(rows))
            prepared = []
            created_awbs = {str(x["awb"]) for x in prior.values()}
            try:
                token = settings.shadowfax_effective_token
                base = str(settings.shadowfax_base_url or "").rstrip("/")
                check(bool(token) and base == "https://dale.shadowfax.in/api", "guard_not_production_shadowfax")
                transport = ShadowfaxHTTPTransport(token=token, base_url=base)
                shopify = ShopifyService()
                warehouse = None
                async with background_job("temporary_shadowfax_rebook", heavy=True):
                    async def verify_booking(number, ref, awb, provider_id, cod, old_awb, event="verified"):
                        # Tracking may lag the synchronous create response. Retrying GET is safe; POST is never repeated.
                        last_error = None
                        for delay in (0, 2, 4):
                            if delay:
                                await asyncio.sleep(delay)
                            try:
                                verify = await transport.track_shipment({"awb": awb})
                                vd = verify["provider_response"]["order_details"]
                                check(verify["awb"] == awb and verify["client_order_id"] == ref and
                                      str(verify["provider_order_id"]) == provider_id and
                                      str(vd.get("payment_mode")).casefold() == "cod" and
                                      decimal(vd.get("cod_amount")) == decimal(cod), "guard_replacement_verification_mismatch")
                                record(event, order=number, ref=ref, old_awb=old_awb, awb=awb, cod=str(cod), status=verify["status"])
                                return
                            except Exception as err:
                                last_error = err
                        record("verify_pending", order=number, ref=ref, awb=awb, **safe_error(last_error))

                    # Reconcile accepted prior creations without issuing another create request for them.
                    for number, order_id, old_awb, cod, product_value in rows:
                        if str(number) in prior:
                            p = prior[str(number)]
                            await verify_booking(str(number), p["ref"], p["awb"], str(p["provider_id"]), cod, old_awb, event="prior_verified")
                    # Read-only preflight. No OS records, Shopify orders, manifests or fulfillments are modified.
                    for number, order_id, old_awb, cod, product_value in rows:
                        number, order_id, old_awb = map(str, (number, order_id, old_awb))
                        ref = number + suffix
                        if number in prior:
                            record("prior_create_not_repeated", order=number, ref=ref, awb=prior[number]["awb"])
                            continue
                        try:
                            check(datetime.now(timezone.utc) < expiry, "guard_expired")
                            with SessionLocal() as db:
                                shipment = get_shipment(db, order_id)
                                check(shipment is not None and shipment.provider == "shadowfax" and
                                      shipment.awb == old_awb and shipment.booking_status == "booked" and
                                      not shipment.terminal_status, "guard_os_original_mismatch")
                                provider_id = str(shipment.provider_order_id or "")
                                pkg = {k: getattr(shipment, k, None) for k in
                                       ("package_weight_kg", "package_length_cm", "package_breadth_cm", "package_height_cm")}
                                durable = current_address(db, order_id)
                                verified_address = dict(durable.address) if durable is not None and durable.verified else None
                            old = await transport.track_shipment({"awb": old_awb})
                            detail = old["provider_response"]["order_details"]
                            check(old["awb"] == old_awb and
                                  old["client_order_id"] == number and
                                  str(old.get("provider_order_id") or "") == provider_id and
                                  str(old["status"]).casefold() == "new", "guard_provider_original_not_new_or_mismatch")
                            check(str(detail.get("payment_mode")).casefold() == "cod" and
                                  decimal(detail.get("cod_amount")) == decimal(cod) and
                                  decimal(detail.get("product_value")) == decimal(product_value), "guard_original_amount_mismatch")
                            order = await shopify.get_order(order_id)
                            check(order.order_id == order_id and order.order_number == number and not order.cancelled_at and
                                  order.payment_type in ("cod", "partial_cod") and
                                  order.cod_collectable_amount == decimal(cod) and
                                  order.external_tracking is not None and
                                  order.external_tracking.awb == old_awb,
                                  "guard_shopify_identity_payment_or_tracking_mismatch")
                            addr = verified_address or (order.shipping_address.model_dump() if order.shipping_address else {})
                            customer = {"name": str(addr.get("customer_name") or addr.get("name") or order.customer_name or "").strip(),
                                        "contact": str(addr.get("phone") or order.phone or "").strip(),
                                        "address_line_1": addr.get("address_line1") or addr.get("address"),
                                        "address_line_2": " ".join(filter(None, [addr.get("address_line2"), addr.get("landmark")])),
                                        "city": addr.get("city"), "state": addr.get("state"), "pincode": str(addr.get("pincode") or "")}
                            check(valid_address(customer), "guard_invalid_canonical_customer_address")
                            original_delivery = address_fields(detail.get("delivery_details") or {})
                            # If the original tracking response supplies unmasked identity, never silently change it.
                            if original_delivery.get("pincode"):
                                check(str(original_delivery["pincode"]) == str(customer["pincode"]), "guard_original_destination_mismatch")
                            if len(phone_tail(original_delivery.get("contact"))) == 10:
                                check(phone_tail(original_delivery["contact"]) == phone_tail(customer["contact"]), "guard_original_phone_mismatch")
                            if valid_address(original_delivery):
                                customer = original_delivery
                            customer["pincode"] = int(customer["pincode"])
                            original_pickup = address_fields(detail.get("pickup_details") or {})
                            if valid_address(original_pickup):
                                pickup = original_pickup
                            else:
                                if warehouse is None:
                                    warehouse = await ShiprocketService().pickup_location_details()
                                check(isinstance(warehouse, dict), "guard_pickup_unavailable")
                                pickup = {"name": warehouse.get("name") or warehouse.get("pickup_location"),
                                          "contact": warehouse.get("phone") or warehouse.get("contact") or warehouse.get("mobile"),
                                          "address_line_1": warehouse.get("address") or warehouse.get("address_1") or warehouse.get("address_line_1"),
                                          "address_line_2": warehouse.get("address_2") or warehouse.get("address_line_2"),
                                          "city": warehouse.get("city"), "state": warehouse.get("state"),
                                          "pincode": warehouse.get("postal_code") or warehouse.get("pincode") or warehouse.get("pin_code")}
                                if original_pickup.get("pincode"):
                                    check(str(original_pickup["pincode"]) == str(pickup["pincode"]), "guard_original_pickup_mismatch")
                            check(valid_address(pickup), "guard_invalid_pickup")
                            pickup["pincode"] = int(pickup["pincode"])
                            products = []
                            for item in order.products:
                                check(bool(item.product_name.strip()) and item.quantity > 0 and item.price >= 0, "guard_product_invalid")
                                line = {"sku_name": item.product_name, "price": float(item.price), "additional_details": {"quantity": item.quantity}}
                                if item.sku:
                                    line["sku_id"] = item.sku
                                products.append(line)
                            check(bool(products), "guard_products_missing")
                            ods = {"client_order_id": ref, "client_name": str(detail.get("client_name") or "Mumchies Foods"),
                                   "product_value": float(decimal(product_value)), "payment_mode": "COD",
                                   "cod_amount": float(decimal(cod)), "total_amount": float(order.order_total), "order_service": "regular"}
                            # The official forward API permits weights to be omitted. Never invent measurements.
                            for field in ("actual_weight", "volumetric_weight"):
                                if detail.get(field) not in (None, "", 0) and decimal(detail[field]) > 0:
                                    ods[field] = float(decimal(detail[field]))
                            if "actual_weight" not in ods or "volumetric_weight" not in ods:
                                # Only use a saved package that has matching per-order provenance and positive measurements.
                                if not all(pkg.values()):
                                    operations = await asyncio.to_thread(OrderOperationsStore.get, order_id)
                                    provenance = operations.get("package_provenance") or {}
                                    pd = operations.get("package_details") or {}
                                    if str(provenance.get("order_id")) == order_id and provenance.get("revision") == operations.get("package_revision"):
                                        pkg = {"package_weight_kg": pd.get("weight_kg"), "package_length_cm": pd.get("length_cm"),
                                               "package_breadth_cm": pd.get("breadth_cm"), "package_height_cm": pd.get("height_cm")}
                                if all(pkg.values()) and all(float(v) > 0 for v in pkg.values()):
                                    ods.setdefault("actual_weight", float(pkg["package_weight_kg"]))
                                    ods.setdefault("volumetric_weight", float(pkg["package_length_cm"]) * float(pkg["package_breadth_cm"]) * float(pkg["package_height_cm"]) / 5000)
                            payload = {"order_type": "marketplace", "order_details": ods,
                                       "customer_details": customer, "pickup_details": {**pickup, "pickup_type": "seller"},
                                       "rts_details": dict(pickup), "return_details": {**pickup, "return_type": "seller"},
                                       "product_details": products}
                            avail = await transport.serviceability({"delivery_pincode": str(customer["pincode"])})
                            check(avail.get("serviceable"), "guard_provider_delivery_not_serviceable")
                            prepared.append((number, old_awb, ref, cod, payload))
                            record("preflight_ok", order=number, ref=ref, cod=str(cod), weights_supplied="actual_weight" in ods and "volumetric_weight" in ods)
                        except Exception as err:
                            record("preflight_failed", order=number, **safe_error(err))
                        await asyncio.sleep(0.5)
                    # A single POST per validated replacement. Every attempt is fsynced before sending.
                    record("preflight_complete", eligible=len(prepared), total=len(rows))
                    for number, old_awb, ref, cod, payload in prepared:
                        if datetime.now(timezone.utc) >= expiry:
                            record("batch_expired_before_create", order=number)
                            break
                        # Check the original is still New immediately before creating its replacement.
                        try:
                            current = await transport.track_shipment({"awb": old_awb})
                            check(current["awb"] == old_awb and current["client_order_id"] == number and
                                  str(current["status"]).casefold() == "new", "guard_original_changed_after_preflight")
                        except Exception as err:
                            record("create_skipped", order=number, **safe_error(err))
                            continue
                        record("create_attempt", order=number, ref=ref)
                        try:
                            result = await transport.create_booking(payload)
                            awb = str(result.get("awb") or "")
                            provider_id = str(result.get("provider_order_id") or "")
                            check(re.fullmatch(r"SF[0-9]{8,16}", awb) is not None and awb != old_awb and
                                  awb not in created_awbs and bool(provider_id), "guard_unconfirmed_create_response")
                            # Preserve the returned AWB before the separate GET verification.
                            created_awbs.add(awb)
                            record("create_response", order=number, ref=ref, awb=awb, provider_id=provider_id)
                        except Exception as err:
                            # Any uncertain CREATE outcome stops the run; don't repeat any POST.
                            record("create_failed_stop", order=number, ref=ref, **safe_error(err))
                            break
                        # A failed read-only verification must not cause a duplicate POST or block other independent orders.
                        await verify_booking(number, ref, awb, provider_id, cod, old_awb)
                        await asyncio.sleep(1)
                    record("batch_finished", responses=len(created_awbs), eligible=len(prepared), expected=len(rows))
            except Exception as err:
                record("batch_failed", **safe_error(err))

    app.state.temporary_shadowfax_rebook_task = asyncio.create_task(run())
