"""Durable touchless support loop. Order data comes only from Shopify."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from zoneinfo import ZoneInfo

from sqlalchemy import select, func, update
from sqlalchemy.exc import IntegrityError

from app.db.session import SessionLocal
from app.models.customer_support import SupportMessage, SupportState
from app.services.customer_support_mail import Gmail, Zoho, MailError
from app.services.customer_support_policy import Decision, decide, order_numbers, pick_order, precheck
from app.services.shopify import ShopifyService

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
    status = {"ignore":"ignored", "escalate":"open", "send":"sending"}[decision.action]
    if status == "sending" and mode() != "live": status = "would_send"
    with SessionLocal() as db:
        item = SupportMessage(id=email.fingerprint, provider=email.provider, remote_id=email.remote_id,
          thread_id=email.thread_id, mailbox=mailbox, sender=email.sender if status!="ignored" else None,
          subject=email.subject if status!="ignored" else None, excerpt=email.body[:5000] if status=="open" else None,
          order_number=decision.order_number, status=status, reason=decision.reason,
          created_at=email.received_at or now(), updated_at=now())
        db.add(item)
        try: db.commit()
        except IntegrityError: return False
    return status == "sending"

def complete(message_id, status, reason=None, excerpt=None):
    with SessionLocal() as db:
        data = {"status":status, "updated_at":now()}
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

async def shopify_decision(email):
    prelim = precheck(email)
    if prelim: return prelim
    numbers = order_numbers(email)
    if len(numbers) > 1: return Decision("escalate", "multiple_order_numbers")
    # Search is constrained by exact sender, and every returned record is independently checked.
    # No internal order read-model, local shipment table, or courier API is used.
    escaped = email.sender.replace("\\", "\\\\").replace('"', '\\"')
    terms = [f'email:"{escaped}"']
    if numbers: terms.append(f'name:"#' + numbers[0] + '"')
    else: terms.append("created_at:>=" + (now()-timedelta(days=60)).date().isoformat())
    try:
        result = await ShopifyService().graphql(QUERY, {"query":" AND ".join(terms)})
        connection = result.get("orders") or {}
        if "nodes" not in connection: return Decision("escalate", "shopify_data_unavailable")
        order = pick_order(email, connection["nodes"], connection.get("pageInfo", {}).get("hasNextPage", True))
        return decide(email, order)
    except Exception:
        log.warning("support_shopify_lookup_failed")
        return Decision("escalate", "shopify_data_unavailable")

async def process(mailbox, item, already_replied):
    if await asyncio.to_thread(known, mailbox.provider, item.remote_id): return
    email = await mailbox.read(item)
    decision = await shopify_decision(email)
    if decision.action == "send":
        if item.remote_id in already_replied or (isinstance(mailbox, Gmail) and await mailbox.has_human_reply(item)):
            decision = Decision("ignore", "already_replied")
    sending = await asyncio.to_thread(claim, mailbox.mailbox, email, decision)
    if not sending: return
    try:
        await mailbox.reply(email, decision.reply)
    except Exception:
        # A timeout can mean accepted but not confirmed. Queue instead of retrying.
        await asyncio.to_thread(complete, email.fingerprint, "open", "send_outcome_uncertain", email.body[:5000])
    else:
        await asyncio.to_thread(complete, email.fingerprint, "auto_replied")

async def poll(mailbox):
    await mailbox.check_identity()
    previous = await asyncio.to_thread(get_state, "cursor_" + mailbox.provider)
    begin = now()
    cutoff = start_at()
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
    failed = False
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
            await asyncio.wait_for(poll(maker(os.environ[env])), timeout=90)
            await asyncio.to_thread(set_state, "health_"+provider, "ok")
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
