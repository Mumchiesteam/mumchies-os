from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ndr import NDRCase, NDREvent
from app.models.shipment_event import ShipmentEvent
from app.services.courier_platform import courier_registry
from app.services.shipment_events import effective_event_status, append_tracking_events, extract_tracking_events, normalize_event_status

LOGGER = logging.getLogger(__name__)
SUPPORTED_PROVIDERS = {"delhivery", "shiprocket", "shadowfax"}
TERMINAL_CLASSIFICATIONS = {"delivered", "rto_complete", "cancelled"}
RTO_PROGRESS = {"rto_initiated", "rto_in_transit"}
TRANSIT = {"in_transit", "out_for_delivery", "reattempt", "delivery_attempted", "picked_up"}
_run_lock = asyncio.Lock()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def provider_name(value: str | None) -> str:
    return str(value or "").strip().casefold()


def valid_tracking_identity(case: NDRCase) -> bool:
    return provider_name(case.provider) in SUPPORTED_PROVIDERS and bool(str(case.awb or "").strip())


def enroll_case(case: NDRCase, *, now: datetime | None = None) -> bool:
    """Enroll only imported/current cases; migrations intentionally do not backfill history."""
    if not valid_tracking_identity(case) or case.tracking_enrolled_at is not None:
        return False
    enrolled = now or datetime.now(timezone.utc)
    case.tracking_enrolled_at = enrolled
    case.tracking_next_attempt_at = enrolled
    case.tracking_expires_at = max(enrolled, _aware(case.first_ndr_at)) + timedelta(days=settings.ndr_tracking_expiry_days)
    case.tracking_attempt_count = 0
    case.tracking_consecutive_failures = 0
    return True


def classify_status(value: Any) -> str:
    normalized = normalize_event_status(value)
    if normalized == "delivered":
        return "delivered"
    if normalized == "rto_delivered":
        return "rto_complete"
    if normalized in RTO_PROGRESS:
        return "rto_in_progress"
    if normalized in TRANSIT:
        return "in_transit_reattempt"
    if normalized == "cancelled":
        return "cancelled"
    return "unknown"


def classify_tracking_result(result: Any) -> str:
    observations = extract_tracking_events(result)
    ranked = {"unknown": 0, "in_transit_reattempt": 1, "rto_in_progress": 2, "cancelled": 3, "rto_complete": 4, "delivered": 4}
    values = [classify_status(item.get("status") or item.get("code")) for item in observations]
    return max(values or [classify_status(result.provider_status or result.status)], key=lambda item: ranked[item])


def _exact_events(db: Session, case: NDRCase) -> list[ShipmentEvent]:
    return db.scalars(
        select(ShipmentEvent).where(
            ShipmentEvent.awb == str(case.awb).strip(),
            ShipmentEvent.provider == provider_name(case.provider),
        ).order_by(ShipmentEvent.provider_event_at.desc().nulls_last(), ShipmentEvent.recorded_at.desc())
    ).all()


def reconcile_persisted_events(db: Session, case: NDRCase) -> str:
    """Classify exact provider/AWB evidence; only completed outcomes resolve."""
    events = _exact_events(db, case)
    terminal = next((event for event in events if classify_status(effective_event_status(event)) in TERMINAL_CLASSIFICATIONS), None)
    evidence = terminal or (events[0] if events else None)
    classification = classify_status(effective_event_status(evidence)) if evidence else "unknown"
    occurred_at = (evidence.provider_event_at or evidence.recorded_at) if evidence else datetime.now(timezone.utc)
    # A conclusive terminal observation is sticky and cannot be downgraded by stale scans.
    if case.tracking_classification in TERMINAL_CLASSIFICATIONS and classification not in TERMINAL_CLASSIFICATIONS:
        return case.tracking_classification
    case.tracking_classification = classification
    case.tracking_classified_at = occurred_at
    if classification not in {"delivered", "rto_complete"}:
        return classification
    outcome = "delivered" if classification == "delivered" else "rto_confirmed"
    if case.resolution_source == "manual" and case.resolution_outcome and case.resolution_outcome != outcome:
        if not db.scalar(select(NDREvent.id).where(NDREvent.case_id == case.id, NDREvent.event_type == "provider_outcome_conflict")):
            db.add(NDREvent(id=str(uuid4()), case_id=case.id, event_type="provider_outcome_conflict", description=f"Provider later reported {outcome.replace('_', ' ').title()}; manual outcome was preserved for audit.", actor_name="Mumchies OS", event_data={"manual_outcome": case.resolution_outcome, "provider_outcome": outcome, "awb": case.awb, "provider": case.provider}))
        return classification
    if not case.resolution_outcome:
        case.current_status = "resolved"
        case.source_lifecycle = "resolved"
        case.resolved_at = occurred_at
        case.resolution_outcome = outcome
        case.resolution_source = "provider"
        case.resolved_by_name = "Mumchies OS"
        case.resolution_note = f"Resolved automatically from persisted {provider_name(case.provider)} tracking evidence."
        event_type = "delivered_resolution" if outcome == "delivered" else "terminal_shipment_resolution"
        db.add(NDREvent(id=str(uuid4()), case_id=case.id, event_type=event_type, description=f"NDR closed after {classification.replace('_', ' ')} was confirmed.", actor_name="Mumchies OS", event_data={"awb": case.awb, "provider": case.provider, "outcome": outcome, "evidence": "shipment_event"}))
    return classification


def eligible_cases(db: Session, *, now: datetime, batch_size: int) -> list[NDRCase]:
    rows = db.scalars(select(NDRCase).where(
        NDRCase.tracking_enrolled_at.is_not(None), NDRCase.current_status != "resolved",
        NDRCase.tracking_next_attempt_at.is_not(None), NDRCase.tracking_next_attempt_at <= now,
        or_(NDRCase.tracking_expires_at.is_(None), NDRCase.tracking_expires_at > now),
    ).order_by((NDRCase.source_lifecycle != "active").asc(), NDRCase.tracking_next_attempt_at.asc()).limit(batch_size)).all()
    return [case for case in rows if valid_tracking_identity(case)]


def _next_interval(case: NDRCase) -> int:
    return settings.ndr_tracking_active_interval_seconds if case.source_lifecycle == "active" else settings.ndr_tracking_inactive_interval_seconds


async def poll_case(db: Session, case: NDRCase, *, now: datetime | None = None) -> str:
    attempted = now or datetime.now(timezone.utc)
    case.tracking_last_attempted_at = attempted
    case.tracking_attempt_count = int(case.tracking_attempt_count or 0) + 1
    try:
        adapter = courier_registry.get(provider_name(case.provider))
        result = await adapter.track_shipment({"provider": provider_name(case.provider), "awb": str(case.awb).strip(), "order_id": case.order_id, "order_number": case.order_number})
        if provider_name(result.provider) != provider_name(case.provider):
            raise ValueError("Tracking adapter returned a mismatched provider identity.")
        if result.tracking_url and result.tracking_url.startswith("https://"):
            case.provider_tracking_url = result.tracking_url
        # append_tracking_events commits before reconciliation by design.
        append_tracking_events(db, order_id=case.order_id or f"ndr:{case.id}", order_number=case.order_number, shipment={"provider": provider_name(case.provider), "awb": str(case.awb).strip()}, result=result, source="ndr_poll")
        case = db.get(NDRCase, case.id)
        classification = reconcile_persisted_events(db, case)
        case.tracking_last_result = "success"
        case.tracking_consecutive_failures = 0
        case.tracking_next_attempt_at = None if classification in TERMINAL_CLASSIFICATIONS else attempted + timedelta(seconds=_next_interval(case))
        db.commit()
        try:
            from app.services.ndr_recovery import recover_case
            await recover_case(db, case, result, now=attempted)
        except Exception:
            db.rollback()
            LOGGER.exception("NDR recovery failed for case=%s", case.id)
        return classification
    except Exception as error:
        db.rollback()
        case = db.get(NDRCase, case.id)
        case.tracking_last_attempted_at = attempted
        case.tracking_attempt_count = int(case.tracking_attempt_count or 0) + 1
        case.tracking_consecutive_failures = int(case.tracking_consecutive_failures or 0) + 1
        status = getattr(error, "http_status", None) or getattr(error, "status_code", None)
        case.tracking_last_result = "not_found" if status == 404 else "provider_error"
        backoff = min(43200, _next_interval(case) * (2 ** min(case.tracking_consecutive_failures - 1, 3)))
        case.tracking_next_attempt_at = attempted + timedelta(seconds=backoff)
        db.commit()
        LOGGER.warning("NDR tracking failed provider=%s case=%s result=%s", provider_name(case.provider), case.id, case.tracking_last_result)
        return case.tracking_last_result


def discover_shadowfax_ndrs(db: Session, *, now: datetime) -> int:
    """Recover fresh direct-Shadowfax NDRs when the dashboard import is unavailable.

    Only timestamped latest scans of an exact AWB are candidates. The outbound
    recovery still performs fresh direct tracking before requesting anything.
    """
    from sqlalchemy import func
    from sqlalchemy.exc import IntegrityError

    ranked = select(ShipmentEvent.id, func.row_number().over(
        partition_by=ShipmentEvent.awb,
        order_by=(ShipmentEvent.provider_event_at.desc(), ShipmentEvent.recorded_at.desc()),
    ).label("rank")).where(
        ShipmentEvent.provider == "shadowfax",
        ShipmentEvent.awb.is_not(None),
        ShipmentEvent.provider_event_at >= now - timedelta(hours=48),
    ).subquery()
    rows = db.scalars(select(ShipmentEvent).join(ranked, ranked.c.id == ShipmentEvent.id).where(
        ranked.c.rank == 1,
        ShipmentEvent.provider_status_code.in_(("nc", "na", "cid", "on_hold")),
    ).limit(200)).all()
    reasons = {"nc": "Customer not contactable", "na": "Delivery not attempted",
               "cid": "Customer asked for future delivery", "on_hold": "Delivery attempt failed"}
    changed = 0
    for scan in rows:
        awb = str(scan.awb or "").strip().upper()
        if not awb or not scan.provider_event_at:
            continue
        case = db.scalar(select(NDRCase).where(NDRCase.source_identity == f"awb:{awb}"))
        if case and (case.provider != "shadowfax" or case.current_status == "resolved" or case.resolution_outcome):
            continue
        if case and case.last_provider_update_at and _aware(case.last_provider_update_at) >= _aware(scan.provider_event_at):
            continue
        events = db.scalars(select(ShipmentEvent).where(
            ShipmentEvent.provider == "shadowfax", ShipmentEvent.awb == scan.awb,
        )).all()
        if any(classify_status(effective_event_status(event)) in TERMINAL_CLASSIFICATIONS | {"rto_in_progress"} for event in events):
            continue
        timestamps = {event.provider_event_at for event in events if event.provider_status_code in reasons and event.provider_event_at}
        attempts = max(1, len(timestamps))
        try:
            with db.begin_nested():
                if case is None:
                    case = NDRCase(id=str(uuid4()), awb=awb, source_identity=f"awb:{awb}",
                        provider="shadowfax", courier_name="Shadowfax Direct", order_id=scan.order_id,
                        order_number=scan.order_number, first_ndr_at=scan.provider_event_at,
                        current_status="new", products=[], cod_amount=0,
                        last_synced_at=scan.recorded_at, last_provider_update_at=scan.provider_event_at)
                    db.add(case)
                    db.flush()
                case.provider_status = "UNDELIVERED"
                case.failure_reason = reasons[scan.provider_status_code]
                case.delivery_attempts = attempts
                case.source_lifecycle = "active"
                case.last_provider_update_at = scan.provider_event_at
                case.last_synced_at = scan.recorded_at
                case.recommended_action = "Review latest delivery exception and arrange redelivery."
                enroll_case(case, now=now)
                case.tracking_next_attempt_at = now
                case.tracking_expires_at = max(now, _aware(case.first_ndr_at)) + timedelta(days=settings.ndr_tracking_expiry_days)
                db.add(NDREvent(id=str(uuid4()), case_id=case.id, event_type="direct_tracking_ndr_discovered",
                    description="NDR discovered from Shadowfax direct shipment tracking.", actor_name="Mumchies OS",
                    event_data={"provider": "shadowfax", "awb": awb, "scan_code": scan.provider_status_code, "attempts": attempts}))
            changed += 1
        except IntegrityError:
            # Concurrent importer may already have created the exact AWB.
            continue
    db.commit()
    return changed


async def run_ndr_tracking_poll(session_factory, *, sleep: Callable[[float], Any] = asyncio.sleep) -> dict[str, int]:
    if _run_lock.locked():
        return {"attempted": 0, "skipped_overlap": 1}
    async with _run_lock:
        with session_factory() as db:
            try:
                discovered = discover_shadowfax_ndrs(db, now=datetime.now(timezone.utc))
                if discovered:
                    LOGGER.info("NDR direct Shadowfax discovery cases=%s", discovered)
            except Exception:
                db.rollback()
                LOGGER.exception("NDR direct Shadowfax discovery failed")
            cases = eligible_cases(db, now=datetime.now(timezone.utc), batch_size=settings.ndr_tracking_poll_batch_size)
            counts: dict[str, int] = {"attempted": 0}
            for index, case in enumerate(cases):
                result = await poll_case(db, case)
                counts["attempted"] += 1
                counts[result] = counts.get(result, 0) + 1
                if index + 1 < len(cases):
                    await sleep(max(.25, settings.ndr_tracking_poll_spacing_seconds))
            return counts


_last_audit = None


def recovery_review(db, now):
    from sqlalchemy import func
    from app.models.courier_issue import CourierIssue
    from app.models.shiprocket import ShiprocketShipment as Shipment

    global _last_audit
    local = now.astimezone(timezone(timedelta(hours=5, minutes=30)))
    if db.get_bind().dialect.name == "postgresql":
        if not db.scalar(select(func.pg_try_advisory_xact_lock(72839461))):
            return
    rows = db.execute(select(NDRCase, NDREvent).join(
        NDREvent, NDREvent.case_id == NDRCase.id).where(
        NDRCase.source_lifecycle == "active",
        NDRCase.current_status == "courier_pending",
        NDRCase.resolution_outcome.is_(None),
        NDRCase.provider.in_(SUPPORTED_PROVIDERS),
        NDREvent.created_at >= now - timedelta(days=7),
        NDREvent.event_type.in_(["auto_ndr_ticket_required", "auto_ndr_uncertain",
                                 "auto_ndr_ticket_uncertain", "auto_ndr_rejected"])
    ).order_by(NDREvent.created_at.desc())).all()
    added = 0
    seen = set()
    for case, event in rows:
        identity = (case.provider, case.awb)
        if not case.awb or identity in seen or case.tracking_classification in TERMINAL_CLASSIFICATIONS | {"rto_in_progress","in_transit_reattempt"}:
            continue
        seen.add(identity)
        if db.scalar(select(NDREvent.id).where(NDREvent.case_id == case.id,
                NDREvent.event_type == "auto_ndr_ticket_accepted",
                NDREvent.created_at >= event.created_at)):
            continue
        if db.scalar(select(CourierIssue.id).where(CourierIssue.awb == case.awb,
                CourierIssue.courier == case.provider.title(), CourierIssue.issue_type == "Delivery Issue",
                or_(CourierIssue.status == "open", CourierIssue.created_at >= event.created_at))):
            continue
        db.add(CourierIssue(awb=case.awb, courier=case.provider.title(), date_raised=local.date(),
            raised_by="Mumchies OS", issue_type="Delivery Issue", status="open",
            notes="NDR review. Check live status and existing tickets before acting. " + event.description))
        added += 1
    db.commit()
    LOGGER.warning("Courier review unresolved=%s new_internal_issues=%s", len(seen), added)
    if local.hour < 7 or _last_audit == local.date():
        return
    for provider in sorted(SUPPORTED_PROVIDERS):
        weights = db.execute(select(Shipment.package_weight_kg, Shipment.package_length_cm,
            Shipment.package_breadth_cm, Shipment.package_height_cm).where(
            func.lower(Shipment.provider) == provider, Shipment.awb.isnot(None),
            Shipment.created_at >= now - timedelta(days=30))).all()
        missing = sum(any(v is None or v <= 0 for v in row) for row in weights)
        disputes = db.scalar(select(func.count(CourierIssue.id)).where(
            CourierIssue.courier == provider.title(), CourierIssue.status == "open",
            CourierIssue.issue_type == "Weight Dispute"))
        actions = db.execute(select(NDREvent.event_type, func.count(NDREvent.id)).join(
            NDRCase, NDRCase.id == NDREvent.case_id).where(NDRCase.provider == provider,
            NDREvent.created_at >= now - timedelta(hours=24),
            NDREvent.event_type.startswith("auto_ndr_", autoescape=True)).group_by(NDREvent.event_type)).all()
        LOGGER.warning("Courier audit provider=%s bookings30d=%s incomplete_packages=%s open_weight_issues=%s billed_feed=unconnected ndr24h=%s",
                       provider, len(weights), missing, disputes, dict(actions))
    _last_audit = local.date()


async def ndr_tracking_poller_loop(session_factory) -> None:
    while True:
        try:
            with session_factory() as db:
                recovery_review(db, datetime.now(timezone.utc))
        except Exception:
            LOGGER.exception("Courier review failed")
        try:
            counts = await run_ndr_tracking_poll(session_factory)
            LOGGER.warning("NDR poll completed counts=%s", counts)
        except Exception:
            LOGGER.exception("NDR tracking poller run failed")
        await asyncio.sleep(max(300, settings.ndr_tracking_poll_interval_seconds))
