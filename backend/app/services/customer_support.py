"""Durable touchless support loop. Order data comes only from Shopify."""
import asyncio
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import re
import logging
import os
from zoneinfo import ZoneInfo

from sqlalchemy import select, func, update
from sqlalchemy.exc import IntegrityError

from app.db.session import SessionLocal
from app.models.customer_support import SupportMessage, SupportState
from app.services.customer_support_mail import Gmail, Zoho, MailError
from app.services.customer_support_policy import parcel_url, Decision, decide, order_numbers, precheck, contact_hints, eligible_orders, pending_orders, ask_order_number, ask_order_details, normalize_name, normalize_phone, customer_ack, amendment_ack, ask_how_to_help, explicit_order_numbers, COURTESY_RE
from app.services.shopify import ShopifyService
from app.services.support_retention import maintain_queue, RETENTION

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
QUERY = """query SupportOrderLookup($query: String!) {
  orders(first: 30, query: $query, sortKey: CREATED_AT, reverse: true) {
    pageInfo { hasNextPage }
    nodes {
      name email createdAt cancelledAt displayFulfillmentStatus
      fulfillments(first: 10) {
        status displayStatus estimatedDeliveryAt deliveredAt
        trackingInfo(first: 10) { company number url }
      }
    }
  }
}"""

def now():
    return datetime.now(timezone.utc)

def mode():
    return os.getenv("SUPPORT_MODE", "off").lower()

def start_at():
    value = datetime.fromisoformat(os.environ["SUPPORT_START_AT"].replace("Z", "+00:00"))
    if value.tzinfo is None: raise ValueError("SUPPORT_START_AT must include timezone")
    return value.astimezone(timezone.utc)

def get_state(key):
    with SessionLocal() as db:
        item = db.get(SupportState, key)
        return item.value if item else ""

def set_state(key, value):
    with SessionLocal() as db:
        item = db.get(SupportState, key)
        if item is None: db.add(SupportState(key=key, value=value, updated_at=now()))
        else: item.value = value; item.updated_at = now()
        db.commit()

def known(provider, remote):
    with SessionLocal() as db:
        return bool(db.scalar(select(SupportMessage.id).where(SupportMessage.provider==provider, SupportMessage.remote_id==remote).limit(1)))

def claim(mailbox, email, decision):
    status = {"ignore":"ignored", "escalate":"open", "send":"sending", "send_escalate":"sending"}[decision.action]
    if decision.action == "ignore" and decision.reason == "courier_notification":
        status = "no_action_required"
    if status == "sending" and mode() != "live": status = "open" if decision.action == "send_escalate" else "would_send"
    with SessionLocal() as db:
        item = SupportMessage(id=email.fingerprint, provider=email.provider, remote_id=email.remote_id,
          thread_id=email.thread_id, mailbox=mailbox, sender=email.sender if status!="ignored" else None,
          subject=email.subject if status!="ignored" else None, excerpt=email.body[:5000] if status in {"open", "sending", "no_action_required"} or decision.action=="send_escalate" else None,
          order_number=decision.order_number, status=status, reason=decision.reason,
          resolved_by="Mumchies OS" if status=="no_action_required" else None,
          resolution="Courier notification — no action required" if status=="no_action_required" else None,
          created_at=email.received_at or now(), updated_at=now())
        db.add(item)
        try: db.commit()
        except IntegrityError: return False
    return status == "sending"

def complete(message_id, status, reason=None, excerpt=None, auto_reply=None):
    with SessionLocal() as db:
        data = {"status":status, "updated_at":now()}
        if auto_reply and reason is None:
            data["auto_reply_body"] = auto_reply
        if status=="open" and reason is None: data["ack_at"]=data["updated_at"]
        if reason is not None: data["reason"] = reason
        if excerpt is not None: data["excerpt"] = excerpt
        db.execute(update(SupportMessage).where(SupportMessage.id==message_id, SupportMessage.status=="sending").values(**data))
        db.commit()

def recover_interrupted():
    # Never re-send a message if a crash could have happened after the provider accepted it.
    with SessionLocal() as db:
        db.execute(update(SupportMessage).where(SupportMessage.status=="sending", SupportMessage.updated_at<now()-timedelta(minutes=10))
                   .values(status="open", reason="send_outcome_uncertain", updated_at=now()))
        db.commit()

HINT_QUERY = QUERY.replace("name email createdAt", """name email phone
      shippingAddress { name phone }
      billingAddress { name phone }
      createdAt""")
CUSTOMER_QUERY = """query SupportCustomerLookup($query: String!) {
  customers(first: 15, query: $query) {
    pageInfo { hasNextPage }
    nodes { id firstName lastName defaultPhoneNumber { phoneNumber } }
  }
}"""
CANDIDATE_QUERY = QUERY.replace("name email createdAt", "name email customer { id } createdAt")

def quote_search(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

def read_connection(result, key):
    connection = result.get(key) or {}
    if not isinstance(connection.get("nodes"), list):
        raise ValueError("Shopify connection unavailable")
    return connection["nodes"], connection.get("pageInfo", {}).get("hasNextPage", True)

def choose_verified(email, rows, incomplete, narrowed=False):
    exact = eligible_orders(email, rows)
    if incomplete:
        return ask_order_number() if not order_numbers(email) and len(pending_orders(exact, now())) > 1 else None
    if len(exact) == 1 and not narrowed:
        return decide(email, exact[0], now())
    if not order_numbers(email):
        pending = pending_orders(exact, now())
        if len(pending) == 1:
            return decide(email, pending[0], now())
        if len(pending) > 1:
            return ask_order_number()
    return None

async def lookup_contact_candidate(service, email, phones, names, numbers):
    """Phone/name are search hints, never proof that the sender owns an order."""
    if len(phones) > 1 or len(names) > 1 or not (phones or names):
        return None
    terms = []
    if phones:
        terms.append("phone:" + quote_search(phones[0]))
    if names:
        words = names[0].split()
        terms.extend(["first_name:" + quote_search(words[0]), "last_name:" + quote_search(words[-1])])
    rows, incomplete = read_connection(await service.graphql(CUSTOMER_QUERY, {"query":" AND ".join(terms)}), "customers")
    matches = [row for row in rows if
               (not phones or normalize_phone((row.get("defaultPhoneNumber") or {}).get("phoneNumber")) == phones[0]) and
               (not names or normalize_name(" ".join(str(row.get(k) or "") for k in ("firstName","lastName"))) == names[0])]
    if incomplete or len(matches) != 1:
        return None
    customer_id = str(matches[0].get("id",""))
    if not re.fullmatch(r"gid://shopify/Customer/\d+", customer_id):
        return None
    terms = ["customer_id:" + customer_id.rsplit("/",1)[1]]
    if numbers:
        terms.append("(name:" + quote_search("#" + numbers[0]) + " OR name:" + quote_search(numbers[0]) + ")")
    else:
        terms.append("created_at:>=" + (now()-timedelta(days=30)).date().isoformat())
    rows, incomplete = read_connection(await service.graphql(CANDIDATE_QUERY, {"query":" AND ".join(terms)}), "orders")
    rows = [row for row in rows if (row.get("customer") or {}).get("id") == customer_id and
            (not numbers or str(row.get("name","")).lstrip("#") == numbers[0])]
    if incomplete:
        return None
    selected = rows if numbers else pending_orders(rows, now())
    verified = [row for row in selected if str(row.get("email") or "").strip().casefold() == email.sender]
    # A customer ID and matching hints may narrow orders; still require exact sender email.
    if len(selected) == 1 and len(verified) == 1:
        return decide(email, verified[0], now())
    if len(selected) > 1 and len(selected) == len(verified) and not numbers:
        return ask_order_number()
    if len(selected) == 1:
        number = str(selected[0].get("name","")).strip()
        if re.fullmatch(r"#?[0-9]{4,10}", number):
            return Decision("escalate", "contact_match_requires_email_verification", "#" + number.lstrip("#"))
    return None

def tracking_link_only(number, rows):
    """Only forward a recognised courier URL for a single exact order and AWB."""
    matches = [r for r in rows if r.get("name") in (number, "#" + number)]
    if len(matches) != 1:
        return None
    order = matches[0]
    if order.get("cancelledAt") or order.get("displayFulfillmentStatus") != "FULFILLED":
        return None
    shipments = [f for f in order.get("fulfillments") or [] if f.get("status") != "CANCELLED"]
    if len(shipments) != 1 or shipments[0].get("status") != "SUCCESS":
        return None
    entries = shipments[0].get("trackingInfo") or []
    if len(entries) != 1:
        return None
    awb = entries[0].get("number") or ""
    url = parcel_url(entries[0])
    if not re.fullmatch(r"[A-Za-z0-9-]{6,40}", awb):
        return None
    if url.rstrip("/") not in {
        f"https://www.delhivery.com/track/package/{awb}",
        f"https://www.delhivery.com/track-v2/package/{awb}",
        f"https://mumchies-foods.shiprocket.co/tracking/{awb}",
        f"https://tracker.shadowfax.in/#/awb/{awb}",
    }:
        return None
    return Decision("send", "order_number_tracking_link", "#" + number,
                    f"Hello,\n\nTrack your parcel here: {url}\n\nWarm regards,\nTeam Mumchies")


async def shopify_decision(email):
    prelim = precheck(email)
    if prelim and prelim.action == "check_customer":
        # A vague message is only answered if this sender is a verified recent buyer.
        try:
            service = ShopifyService()
            rows, _ = read_connection(await service.graphql(QUERY, {"query":"email:" + quote_search(email.sender) + " AND created_at:>=" + (now()-timedelta(days=60)).date().isoformat()}), "orders")
            if any(str(row.get("email") or "").strip().casefold() == email.sender for row in rows):
                return ask_how_to_help()
            return Decision("ignore", "not_customer_support")
        except Exception:
            log.warning("support_customer_identity_lookup_failed")
            return Decision("escalate", "unknown_customer_identity")
    if prelim and prelim.reason == "contact_amendment_requested":
        # Read-only identification for the operations queue. Never disclose shipment data or mutate the order.
        try:
            numbers = explicit_order_numbers(email)
            if len(numbers) > 1: return prelim
            terms = ["email:" + quote_search(email.sender)]
            if numbers:
                terms.append("(name:" + quote_search("#" + numbers[0]) + " OR name:" + quote_search(numbers[0]) + ")")
            else:
                terms.append("created_at:>=" + (now()-timedelta(days=30)).date().isoformat())
            rows, incomplete = read_connection(await ShopifyService().graphql(QUERY, {"query":" AND ".join(terms)}), "orders")
            verified = [row for row in rows if str(row.get("email") or "").strip().casefold() == email.sender and (not numbers or str(row.get("name","")).lstrip("#") == numbers[0])]
            candidates = verified if numbers else pending_orders(verified, now())
            if not incomplete and len(candidates) == 1:
                number = str(candidates[0].get("name","")).strip()
                if re.fullmatch(r"#?[0-9]{4,10}", number):
                    return amendment_ack(email, "#" + number.lstrip("#"))
        except Exception:
            log.warning("support_amendment_lookup_failed")
        return prelim
    if prelim: return prelim
    numbers = order_numbers(email)
    if len(numbers) > 1: return ask_order_number()
    phones, names = contact_hints(email)
    service = ShopifyService()
    query = HINT_QUERY if (phones or names) and not numbers else QUERY
    link_lookup = bool(numbers and explicit_order_numbers(email))
    terms = ["email:" + quote_search(email.sender)]
    if numbers:
        terms.append("(name:" + quote_search("#" + numbers[0]) + " OR name:" + quote_search(numbers[0]) + ")")
    else:
        terms.append("created_at:>=" + (now()-timedelta(days=60)).date().isoformat())
    try:
        rows, incomplete = read_connection(await service.graphql(query, {"query":" AND ".join(terms)}), "orders")
        narrowed = False
        if incomplete and not numbers:
            terms[-1] = "created_at:>=" + (now()-timedelta(days=30)).date().isoformat()
            rows, incomplete = read_connection(await service.graphql(query, {"query":" AND ".join(terms)}), "orders")
            narrowed = True
        verified = choose_verified(email, rows, incomplete, narrowed)
        if verified:
            return verified
        if link_lookup and not incomplete:
            rows, incomplete = read_connection(await service.graphql(QUERY, {"query": terms[-1]}), "orders")
            if incomplete:
                return Decision("escalate", "incomplete_shopify_search")
            link = tracking_link_only(numbers[0], rows)
            if link:
                return link
        if (phones or names) and not incomplete:
            candidate = await lookup_contact_candidate(service, email, phones, names, numbers)
            if candidate:
                return candidate
        if incomplete:
            return Decision("escalate", "incomplete_shopify_search")
        if numbers:
            return Decision("escalate", "order_email_unverified")
        return ask_order_details()
    except Exception:
        log.warning("support_shopify_lookup_failed")
        return Decision("escalate", "shopify_data_unavailable")

def is_clarification_reply(email):
    if not email.has_prior_thread or not email.authenticated or not email.direct:
        return False
    with SessionLocal() as db:
        latest = db.execute(select(SupportMessage.reason, SupportMessage.status)
            .where(SupportMessage.provider == email.provider, SupportMessage.thread_id == email.thread_id,
                   SupportMessage.sender == email.sender)
            .order_by(SupportMessage.created_at.desc()).limit(1)).first()
        return bool(latest and latest[0] in {"clarify_order_number", "clarify_order_details", "clarify_support_intent"} and latest[1] == "auto_replied")

def clarification_input(email):
    # Only a reply to our own order-number request may bypass the normal follow-up escalation.
    if COURTESY_RE.fullmatch(email.body) or not is_clarification_reply(email):
        return email
    body = email.body
    if normalize_phone(body.strip()):
        body = "Phone: " + body.strip()
    elif re.fullmatch(r"\s*#?\d{4,10}\s*", body):
        body = "Order #" + body.strip().lstrip("#")
    updated = replace(email, has_prior_thread=False, subject="Order status: " + email.subject, body=body)
    return updated if len(order_numbers(updated)) == 1 or any(contact_hints(updated)) else replace(email, has_prior_thread=False)

async def process(mailbox, item, already_replied):
    if await asyncio.to_thread(known, mailbox.provider, item.remote_id): return
    email = await mailbox.read(item)
    if email.received_at and email.received_at <= now() - RETENTION:
        return
    decision_input = await asyncio.to_thread(clarification_input, email)
    decision = await shopify_decision(decision_input)
    if decision_input is not email and decision.reason in {"clarify_order_details", "clarify_order_number", "clarify_support_intent"}:
        decision = Decision("escalate", "clarification_unresolved")
    if decision.action == "escalate" and email.authenticated and email.direct and decision.reason not in {"sender_verification", "unknown_customer_identity"}:
        decision = customer_ack(decision.reason, decision.order_number)
    if decision.action in {"send", "send_escalate"}:
        if item.remote_id in already_replied or (isinstance(mailbox, Gmail) and await mailbox.has_human_reply(item)):
            decision = Decision("escalate", decision.reason) if decision.action == "send_escalate" else Decision("ignore", "already_replied")
    sending = await asyncio.to_thread(claim, mailbox.mailbox, email, decision)
    if not sending: return
    try:
        await mailbox.reply(email, decision.reply)
    except Exception:
        # A timeout can mean accepted but not confirmed. Queue instead of retrying.
        await asyncio.to_thread(complete, email.fingerprint, "open", "send_outcome_uncertain", email.body[:5000])
    else:
        await asyncio.to_thread(complete, email.fingerprint, "open" if decision.action == "send_escalate" else "auto_replied", auto_reply=decision.reply)

async def poll(mailbox):
    await mailbox.check_identity()
    previous = await asyncio.to_thread(get_state, "cursor_" + mailbox.provider)
    begin = now()
    cutoff = max(start_at(), begin - RETENTION)
    if previous:
        cutoff = max(cutoff, datetime.fromisoformat(previous)-timedelta(minutes=5))
    items = await mailbox.list_messages(cutoff)
    replied = set()
    if isinstance(mailbox, Zoho):
        replied = {entry.remote_id for entry in await mailbox.list_messages(cutoff, responded=True)}
    failed = False
    for item in reversed(items):
        try: await process(mailbox, item, replied)
        except Exception:
            failed = True
            log.warning("support_message_processing_failed provider=%s", mailbox.provider)
    if failed: raise MailError("message_processing_incomplete")
    await asyncio.to_thread(set_state, "cursor_" + mailbox.provider, begin.isoformat())

def digest_claim(day_key):
    with SessionLocal() as db:
        db.add(SupportState(key=day_key, value="sending", updated_at=now()))
        try: db.commit(); return True
        except IntegrityError: return False

def digest_body(period_start):
    with SessionLocal() as db:
        recent = dict(db.execute(select(SupportMessage.status, func.count()).where(SupportMessage.updated_at>=period_start).group_by(SupportMessage.status)).all())
        reasons = dict(db.execute(select(SupportMessage.reason, func.count()).where(SupportMessage.status=="open").group_by(SupportMessage.reason)).all())
        oldest = db.scalar(select(func.min(SupportMessage.created_at)).where(SupportMessage.status=="open"))
        oldest_items = db.execute(select(SupportMessage.created_at, SupportMessage.provider, SupportMessage.order_number, SupportMessage.reason).where(SupportMessage.status=="open").order_by(SupportMessage.created_at.asc()).limit(20)).all()
        health = {p: (db.get(SupportState, "health_"+p).value if db.get(SupportState, "health_"+p) else "not connected") for p in ("zoho","gmail")}
    lines = ["Mumchies OS — daily customer support summary", "",
        f"Auto-replied in the last 24 hours: {recent.get('auto_replied', 0)}",
        f"Unresolved escalations: {sum(reasons.values())}",
        f"Escalations resolved in the last 24 hours: {recent.get('resolved',0)}"]
    if oldest: lines.append("Oldest unresolved item received: " + oldest.isoformat())
    if reasons:
        lines.extend(["", "Open escalations by reason:"] + [f"- {key.replace('_',' ')}: {value}" for key,value in sorted(reasons.items())])
    if oldest_items:
        lines.extend(["", "Oldest open cases (up to 20):"] + [f"- {row.created_at.isoformat()} | {row.provider} | {row.order_number or 'Unverified order'} | {row.reason.replace('_',' ')}" for row in oldest_items])
    lines.extend(["", "Mailbox monitoring:"] + [f"- {key}: {value}" for key,value in health.items()])
    lines.extend(["", "Review Customer Support in Mumchies OS: " + os.getenv("SUPPORT_OS_URL", "Open Mumchies OS."), "", "No customer personal information is included in this summary."])
    return "\n".join(lines)

async def send_digest(gmail):
    local = now().astimezone(IST)
    # At or after 9am, catch up once the service becomes healthy.
    if mode() != "live" or local.hour < 9: return
    key = "digest_" + local.date().isoformat()
    if await asyncio.to_thread(get_state, key): return
    await gmail.check_identity()
    body = await asyncio.to_thread(digest_body, now()-timedelta(days=1))
    if not await asyncio.to_thread(digest_claim, key): return
    try:
        recipient = os.environ["SUPPORT_DIGEST_TO"]
        await gmail.send(recipient, "Mumchies OS — Customer Support Escalations — " + local.date().isoformat(), body)
    except Exception:
        await asyncio.to_thread(set_state, key, "send_outcome_uncertain")
        await asyncio.to_thread(set_state, "digest_health", "send_outcome_uncertain")
    else:
        await asyncio.to_thread(set_state, key, "sent")
        await asyncio.to_thread(set_state, "digest_health", "sent")

async def verify_contact_queries():
    # A one-time read-only schema/access check against the same production Shopify credentials.
    for key, query, connection, search in (
        ("setup_contact_orders", HINT_QUERY, "orders", "created_at:>=" + now().date().isoformat()),
        ("setup_contact_customers", CUSTOMER_QUERY, "customers", "id:>0"),
        ("setup_contact_candidate", CANDIDATE_QUERY, "orders", "created_at:>=" + now().date().isoformat()),
    ):
        if await asyncio.to_thread(get_state, key):
            continue
        try:
            read_connection(await ShopifyService().graphql(query, {"query":search}), connection)
            await asyncio.to_thread(set_state, key, "ok")
            log.info("%s_ok", key)
        except Exception:
            await asyncio.to_thread(set_state, key, "failed")
            log.warning("%s_failed", key)

async def run_once():
    """One bounded scheduled invocation; never start OS background services."""
    current = mode()
    if current not in {"off", "test", "live"}:
        raise ValueError("invalid support mode")
    if current == "off":
        if os.getenv("DATABASE_URL"):
            await asyncio.to_thread(set_state, "worker_mode", "off")
            await asyncio.to_thread(set_state, "worker_health", "disabled")
            if os.getenv("SUPPORT_SETUP_CHECK") == "1" or os.getenv("SUPPORT_ZOHO_AUTH_CODE"):
                from app.services.customer_support_setup import off_setup
                await off_setup(get_state, set_state, digest_claim, ShopifyService(), QUERY)
        log.info("support_cron_disabled")
        return
    if not os.getenv("DATABASE_URL"):
        raise ValueError("DATABASE_URL required for support cron")
    start_at()
    if current == "live" and not os.getenv("SUPPORT_DIGEST_TO"):
        raise ValueError("missing digest recipient")
    await asyncio.to_thread(set_state, "worker_mode", current)
    await asyncio.to_thread(set_state, "worker_health", "running")
    await asyncio.to_thread(recover_interrupted)
    try:
        await asyncio.wait_for(verify_contact_queries(), timeout=30)
    except Exception:
        log.warning("support_contact_verification_incomplete")
    failed = False
    if current == "live":
        try:
            await asyncio.to_thread(maintain_queue, SessionLocal, now())
        except Exception:
            failed = True
            log.warning("support_queue_maintenance_failed")
    # Send the daily summary before polling so a slow mailbox cannot delay it.
    if current == "live":
        try:
            gmail = Gmail(os.environ["SUPPORT_GMAIL_ADDRESS"])
            await asyncio.wait_for(send_digest(gmail), timeout=45)
        except Exception:
            failed = True
            log.warning("customer_support_digest_unavailable")
            await asyncio.to_thread(set_state, "digest_health", "send_failed")
    for provider, maker, env in [("zoho", Zoho, "SUPPORT_ZOHO_ADDRESS"), ("gmail", Gmail, "SUPPORT_GMAIL_ADDRESS")]:
        try:
            if provider == "zoho" and not all(os.getenv("SUPPORT_ZOHO_" + k) for k in ("REFRESH_TOKEN","ACCOUNT_ID","INBOX_ID")):
                from app.services.customer_support_setup import load_credentials
                await asyncio.to_thread(load_credentials)
            box = maker(os.environ[env])
            await asyncio.wait_for(poll(box), timeout=90)
            await asyncio.to_thread(set_state, "health_"+provider, "ok")
            if current == "live":
                from app.services.support_staff import drain
                await asyncio.wait_for(drain(box, SessionLocal, now), timeout=75)
            if current == "live" and now() < datetime(2026,12,22,tzinfo=timezone.utc):
                try:
                    from app.services.support_review import review
                    await asyncio.wait_for(review(box, SessionLocal, claim, get_state, set_state), timeout=65)
                except Exception as exc:
                    log.warning("support_review_incomplete provider=%s type=%s", provider, type(exc).__name__)
        except Exception:
            failed = True
            log.warning("customer_support_mailbox_unavailable provider=%s", provider)
            await asyncio.to_thread(set_state, "health_"+provider, "poll_failed")
    await asyncio.to_thread(set_state, "worker_health", "degraded" if failed else "ok")
    log.info("support_cron_complete mode=%s status=%s", current, "degraded" if failed else "ok")
    if failed:
        raise RuntimeError("one or more support tasks failed")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_once())
