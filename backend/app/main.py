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
                async for page in service.iter_orders_created_between(now - timedelta(days=90), now):
                    def persist_page(rows=page) -> None:
                        with SessionLocal() as db:
                            cache_orders(db, rows)
                    await asyncio.to_thread(persist_page)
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


@app.on_event("startup")
async def check_existing_shipping_document():
    """Temporary deployment verification. No routes, writes, or booking requests."""
    async def verify():
        await asyncio.sleep(8)
        log = logging.getLogger("uvicorn.error")
        try:
            from io import BytesIO
            from pypdf import PdfReader
            from app.models.shiprocket import ShiprocketShipment as Shipment
            from app.services.courier_platform import courier_registry
            from app.services.label_printing import shadowfax_print_ready_pdf
            with SessionLocal() as db:
                awb = db.scalar(select(Shipment.awb).where(
                    Shipment.provider == "shadowfax", Shipment.booking_status == "booked",
                    Shipment.booked_at >= datetime(2026, 12, 15, 5, 38, 34, tzinfo=timezone.utc),
                    Shipment.booked_at < datetime(2026, 12, 15, 5, 38, 35, tzinfo=timezone.utc)))
            if not awb:
                log.warning("os_verify no matching shipment")
                return
            adapter = courier_registry.get("shadowfax")
            log.warning("os_verify configured=%s labels=%s polling=%s", adapter.configured,
                        settings.shadowfax_unified_label_enabled, settings.shadowfax_tracking_poll_enabled)
            try:
                label = await adapter.download_label({"awb": awb})
                original = PdfReader(BytesIO(label.content)).pages
                pages = PdfReader(BytesIO(shadowfax_print_ready_pdf(label.content))).pages
                log.warning("os_verify original=%s box=%s print=%s box=%s contains_awb=%s",
                            len(original), tuple(original[0].mediabox), len(pages), tuple(pages[0].mediabox),
                            awb in pages[0].extract_text())
            except Exception as exc:
                reasons = ["Untrusted Shadowfax", "Shadowfax did not provide", "Shadowfax returned no printable", "Could not fetch", "Shadowfax returned a non-JSON", "Shadowfax label download"]
                reason = next((r for r in reasons if str(exc).startswith(r)), "other")
                log.warning("os_verify label error=%s http=%s category=%s", type(exc).__name__, getattr(exc, "http_status", None), reason)
            result = await adapter.track_shipment({"awb": awb})
            log.warning("os_verify tracking=%s has_link=%s", result.status.value, bool(result.tracking_url))
        except Exception as exc:
            log.warning("os_verify read error=%s http=%s", type(exc).__name__, getattr(exc, "http_status", None))
    if datetime.now(timezone.utc) < datetime(2026, 12, 15, 6, 30, tzinfo=timezone.utc):
        app.state.document_check = asyncio.create_task(verify())
