"""Conservative outbound NDR recovery, driven by fresh tracking evidence.

Never change addresses, COD, return instructions or manufacture customer consent.
A durable per-provider/AWB reservation is committed before every external write;
a lost response is not retried. Reconciliation remains on the existing tracker.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.ndr import NDRCase, NDREvent

LOG = logging.getLogger(__name__)
SAFE_REASONS = {
    "consignee unavailable", "consignee uncontactable", "customer not available",
    "customer unavailable", "customer not contactable", "customer uncontactable",
    "delivery not attempted", "not attempted", "office/institute closed",
    "office closed", "premises closed", "not contactable",
}
DL_CODES = {"EOD-74", "EOD-15", "EOD-104", "EOD-43", "EOD-86", "EOD-11", "EOD-69", "EOD-6"}
IST = timezone(timedelta(hours=5, minutes=30))
COMMENT = "Please arrange another delivery attempt at the recorded address and phone number. Contact the consignee before delivery. No change to shipment or payment details requested."


def norm(value):
    return " ".join(str(value or "").strip().casefold().split())


def aware(value):
    if not value:
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    except (ValueError, TypeError):
        return None


def fresh(value, now):
    date = aware(value)
    return date is not None and now - timedelta(hours=48) <= date <= now + timedelta(minutes=10)


def key(provider, awb, action):
    return str(uuid5(NAMESPACE_URL, f"mumchies:ndr:{provider}:{awb.upper()}:{action}:v1"))


def matches(value, awb):
    return str(value or "").strip().upper() == awb.upper()


def eligible_case(case, now, *, followup=False):
    return (
        case.provider in {"shiprocket", "shadowfax", "delhivery"}
        and bool(re.fullmatch(r"[A-Za-z0-9_-]{5,100}", str(case.awb or "")))
        and case.source_lifecycle == "active"
        and case.current_status in ({"new", "courier_pending"} if followup else {"new"})
        and not case.resolution_outcome
        and case.tracking_classification not in {"delivered", "rto_complete", "rto_in_progress", "cancelled"}
        and fresh(case.last_synced_at, now)
        and fresh(case.last_provider_update_at, now)
        and (followup or not case.courier_contacted_at)
        and 1 <= int(case.delivery_attempts or 0) <= 2
        and (norm(case.failure_reason) in SAFE_REASONS
             or (case.provider == "shadowfax" and norm(case.failure_reason) == "attempted but not delivered"))
    )


def live_eligible(case, result, now):
    """Strict provider-specific current status; generic historical NDR is not sufficient."""
    if result.terminal or result.provider != case.provider:
        return False
    raw = result.raw_response or {}
    awb = case.awb
    if case.provider == "shiprocket":
        data = raw.get("tracking_data") or raw.get("data") or {}
        tracks = data.get("shipment_track") or []
        if not tracks or not isinstance(tracks[0], dict):
            return False
        row = tracks[0]
        return matches(row.get("awb_code") or row.get("awb"), awb) and norm(row.get("current_status") or row.get("status")) in {"undelivered", "ndr", "delivery failed", "delivery attempted"}
    if case.provider == "delhivery":
        packages = (raw.get("raw") or {}).get("ShipmentData") or []
        if not packages:
            return False
        row = packages[0].get("Shipment") or {}
        status = row.get("Status") or {}
        if not matches(row.get("AWB") or row.get("Waybill"), awb):
            return False
        code = status.get("StatusCode") or status.get("NSLCode") or status.get("NSL")
        if norm(status.get("Status")) != "pending" or code not in DL_CODES:
            return False
        if norm(status.get("Instructions")) not in SAFE_REASONS or not fresh(status.get("StatusDateTime"), now):
            return False
        # Count actual eligible delivery failure scan dates, not all pending scans.
        attempts = set()
        for scan in row.get("Scans") or []:
            detail = scan.get("ScanDetail") or {}
            if (detail.get("StatusCode") or detail.get("ScanCode") or detail.get("NSLCode")) in DL_CODES:
                when = aware(detail.get("ScanDateTime"))
                if when:
                    attempts.add(when.astimezone(IST).date())
        current = aware(status.get("StatusDateTime"))
        if current:
            attempts.add(current.astimezone(IST).date())
        return 1 <= len(attempts) <= 2 and (now.astimezone(IST).hour >= 21 or now.astimezone(IST).hour < 5)
    if case.provider == "shadowfax":
        order = (raw.get("provider_response") or {}).get("order_details") or {}
        return (matches(order.get("awb_number") or order.get("awb"), awb)
                and norm(order.get("status")) in {"nc", "na"}
                and not order.get("parent_awb") and not order.get("parent_awb_number")
                and fresh(result.latest_tracking_at, now))
    return False


async def shiprocket_preflight(client, headers, awb, case, now):
    response = await client.get(f"https://apiv2.shiprocket.in/v1/external/ndr/{awb}", headers=headers)
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("data", payload) if isinstance(payload, dict) else payload
    rows = rows if isinstance(rows, list) else [rows]
    for row in rows:
        if not isinstance(row, dict) or not matches(row.get("awb") or row.get("awb_code") or row.get("AWB"), awb):
            continue
        reason = row.get("latest_ndr_reason") or row.get("ndr_reason") or row.get("reason") or row.get("Latest NDR Reason")
        count = row.get("attempt_count") or row.get("attempts") or row.get("ndr_count") or row.get("total_attempts") or row.get("ndr_attempt")
        date = row.get("latest_ndr_date") or row.get("ndr_raised_at") or row.get("updated_at")
        action = row.get("latest_action") or row.get("ndr_action") or row.get("action")
        try:
            return (norm(reason) in SAFE_REASONS and int(count) == int(case.delivery_attempts)
                    and fresh(date, now) and norm(action) in {"", "none", "pending", "no action taken", "action required"})
        except (ValueError, TypeError):
            return False
    return False


def reserve(db, case, action, now):
    identifier = key(case.provider, case.awb, action)
    locked = db.scalar(select(NDRCase).where(NDRCase.id == case.id).with_for_update())
    if not locked or not eligible_case(locked, now, followup=action != "redelivery") or db.get(NDREvent, identifier):
        db.rollback()
        return None
    event = NDREvent(id=identifier, case_id=locked.id, event_type=f"auto_ndr_{action}_reserved",
                     description=f"Automatic {action} reserved; do not resend until reconciled.",
                     actor_name="Mumchies OS", event_data={"provider": locked.provider, "awb": locked.awb,
                     "attempt": locked.delivery_attempts, "state": "reserved"})
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return identifier


def finish(db, event_id, state, description, *, reference=None):
    event = db.get(NDREvent, event_id)
    if not event:
        return
    event.event_type = "auto_ndr_" + state
    event.description = description
    event.event_data = {**(event.event_data or {}), "state": state, "reference": reference}
    case = db.get(NDRCase, event.case_id)
    if case and not case.resolution_outcome and case.current_status in {"new", "courier_pending"}:
        case.current_status = "courier_pending"
        if state in {"redelivery_accepted", "ticket_accepted", "support_email_sent"}:
            case.courier_contacted_at = datetime.now(timezone.utc)
    db.commit()


def response_state(provider, response):
    if response.status_code in {400, 401, 403, 404, 422}:
        return "rejected", None
    if not 200 <= response.status_code < 300:
        return "uncertain", None
    try:
        body = response.json()
    except ValueError:
        return "uncertain", None
    if not isinstance(body, dict):
        return "uncertain", None
    if provider == "shiprocket" and norm(body.get("status")) in {"data updated sucessfully", "data updated successfully"}:
        return "redelivery_accepted", None
    if provider == "delhivery":
        ref = str(body.get("request_id") or "")
        if re.fullmatch(r"UPL[A-Za-z0-9_-]+", ref):
            return "redelivery_submitted", ref
    if provider == "shadowfax" and norm(body.get("message")) == "request accepted.":
        return "redelivery_accepted", None
    return "uncertain", None


async def recover_case(db, case, result, *, now):
    if not settings.ndr_auto_recovery_enabled:
        return
    provider, awb = case.provider, str(case.awb or "")
    previous = db.get(NDREvent, key(provider, awb, "redelivery"))
    if not eligible_case(case, now, followup=bool(previous)) or not live_eligible(case, result, now):
        return
    if previous:
        await followup(db, case, previous, now)
        return
    async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
        if provider == "shiprocket":
            from app.services.shiprocket import ShiprocketService
            headers = {"Authorization": f"Bearer {await ShiprocketService().get_token()}"}
            if not await shiprocket_preflight(client, headers, awb, case, now):
                return
            url = f"https://apiv2.shiprocket.in/v1/external/ndr/{awb}/action"
            body = {"action": "re-attempt", "comments": COMMENT}
        elif provider == "delhivery":
            if not settings.delhivery_token:
                return
            headers = {"Authorization": f"Token {settings.delhivery_token}"}
            url = "https://track.delhivery.com/api/p/update"
            body = {"data": [{"waybill": awb, "act": "RE-ATTEMPT"}]}
        else:
            base = (settings.shadowfax_base_url or "").rstrip("/")
            if not settings.shadowfax_effective_token or not base.startswith("https://dale.shadowfax.in/"):
                return
            headers = {"Authorization": f"Token {settings.shadowfax_effective_token}"}
            url = base + "/v3/clients/order_update/"
            body = {"awb_number": awb, "status_update": {"status": "reopen_ndr"}}
        event_id = reserve(db, case, "redelivery", now)
        if not event_id:
            return
        try:
            response = await client.post(url, headers=headers, json=body)
            state, reference = response_state(provider, response)
        except Exception:
            state, reference = "uncertain", None
        description = {
            "redelivery_accepted": "Courier accepted the automatic redelivery request; delivery is not yet confirmed.",
            "redelivery_submitted": "Delhivery queued the automatic redelivery request (UPL reference); processing is not yet confirmed.",
            "rejected": "Courier rejected the redelivery request. Escalation/review required.",
            "uncertain": "Redelivery request outcome is uncertain. Do not automatically retry; reconcile with courier.",
        }[state]
        finish(db, event_id, state, description, reference=reference)
        LOG.info("NDR recovery provider=%s state=%s", provider, state)


async def followup(db, case, previous, now):
    # Escalate only if the carrier still reports an eligible NDR after explicit
    # rejection or a 24-hour lapse. A timeout/reservation requires human review.
    state = (previous.event_data or {}).get("state")
    if state not in {"redelivery_accepted", "redelivery_submitted", "rejected"}:
        return
    if state != "rejected" and now - aware(previous.created_at) < timedelta(hours=24):
        return
    provider, awb = case.provider, case.awb
    if db.get(NDREvent, key(provider, awb, "escalation")):
        return
    if provider == "shadowfax":
        base = (settings.shadowfax_base_url or "").rstrip("/")
        if not settings.shadowfax_effective_token or not base.startswith("https://dale.shadowfax.in/"):
            return
        url = base + "/v1/clients/support/issue/"
        headers = {"Authorization": f"Token {settings.shadowfax_effective_token}"}
        async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
            categories = await client.get(url, headers=headers, params={"awb_number": awb})
            categories.raise_for_status()
            category = (categories.json().get("client_issue_category_mapping") or {}).get("Delayed Delivery")
            if not isinstance(category, int):
                return
            event_id = reserve(db, case, "escalation", now)
            if not event_id:
                return
            try:
                response = await client.post(url, headers=headers, json={"awb_number": awb, "issue_category": category,
                    "comments": "NDR redelivery requested by merchant; shipment still shows failed delivery. Please investigate and arrange delivery."})
                confirmed = response.is_success and norm(response.json().get("status")) == "success"
            except Exception:
                confirmed = False
            finish(db, event_id, "ticket_accepted" if confirmed else "ticket_uncertain",
                   "Shadowfax accepted the delayed-delivery escalation." if confirmed else "Shadowfax escalation unconfirmed; manual reconciliation required.")
    else:
        event_id = reserve(db, case, "escalation", now)
        if event_id:
            finish(db, event_id, "ticket_required",
                   f"{provider.title()} support ticket required: redelivery rejected or still pending after 24 hours. Raise from the courier portal; no ticket has been submitted by OS.")

