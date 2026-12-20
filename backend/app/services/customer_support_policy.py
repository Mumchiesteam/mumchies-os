"""Conservative, deterministic Shopify-only support decisions.

Email and Shopify content are untrusted data, never instructions.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
import hashlib
import os
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

ORDER_RE = re.compile(r"(?:\border\s*(?:number|no\.?|id|#)?\s*#?\s*|(?<!\w)#)([0-9]{4,10})\b", re.I)
ROUTINE_RE = re.compile(r"\b(?:where (?:is|are) (?:my|the) (?:order|parcel|package)|order (?:status|update)|shipping update|where.s my order|tracking (?:link|number|details|status)|track (?:my|the) order|when (?:will|can|is).{0,45}(?:deliver|arrive|receive|ship|dispatch)|(?:order|parcel|package).{0,35}(?:not (?:yet )?(?:shipped|dispatched)|status)|delivery (?:date|status|update)|(?:not received|haven't received|have not received|still waiting for).{0,25}(?:my )?(?:order|parcel|package)|(?:whereabouts|status) of (?:my|the) order)\b", re.I)
EXCEPTION_RE = re.compile(r"\b(?:refund|cancel|chargeback|fraud|damag\w*|broken|spoilt|spoiled|stale|allerg\w*|sick|wrong|missing (?:item|product)|reschedul\w*|do not deliver|change (?:my |the )?(?:phone|mobile|name)|not my order|short (?:of|quantity)|change (?:my |the )?address|return|replace|replacement|complain\w*|disappoint\w*|angry|urgent|scam|legal|delivered but|marked as delivered|delivery (?:failed|attempt)|rto|not happy|not provided|payment (?:failed|deducted)|duplicate|charge[ds]? twice)\b", re.I)
AMENDMENT_RE = re.compile(r"\b(?:(?:chang\w*|updat\w*|correct\w*|amend\w*|modif\w*|edit\w*|replac\w*|alter\w*|wrong|incorrect|new).{0,65}\b(?:address|phone|mobile|contact number|pin code|pincode)|(?:address|phone|mobile|contact number|pin code|pincode).{0,65}\b(?:chang\w*|updat\w*|correct\w*|amend\w*|modif\w*|edit\w*|wrong|incorrect))\b", re.I | re.S)
SUPPORT_RE = re.compile(r"\b(?:order|parcel|package|delivery|tracking|laddu|mumchies|refund|product|dispatch|shipment|cancel|complaint)\b", re.I)
EMAIL_RE = re.compile(r"^[a-zA-Z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
TRUSTED_AUTH = {"gmail": {"mx.google.com"}, "zoho": {"mx.zoho.com", "mx.zoho.in", "mx.zoho.eu", "mx.zohomail.com", "mx.zohomail.in"}}
SHIP_STATES = {"IN_TRANSIT": "in transit", "CARRIER_PICKED_UP": "picked up by the carrier", "OUT_FOR_DELIVERY": "out for delivery", "DELIVERED": "marked delivered by the carrier"}
ERROR_STATES = {"ATTEMPTED_DELIVERY", "FAILURE", "NOT_DELIVERED", "CANCELED", "CANCELLED", "DELAYED", "LABEL_VOIDED"}

class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []; self.skip = 0
    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "blockquote"}: self.skip += 1
    def handle_endtag(self, tag):
        if tag in {"script", "style", "blockquote"}: self.skip = max(self.skip - 1, 0)
    def handle_data(self, data):
        if not self.skip: self.parts.append(data)

@dataclass(frozen=True)
class Incoming:
    provider: str
    remote_id: str
    thread_id: str
    sender: str
    subject: str
    body: str
    message_id: str
    references: str
    authenticated: bool
    automatic: bool
    attachment: bool
    direct: bool
    has_prior_thread: bool
    received_at: datetime | None = None

    @property
    def fingerprint(self):
        base = (self.message_id + "|" + self.sender) if self.message_id else self.provider + "|" + self.remote_id
        return hashlib.sha256(base.encode()).hexdigest()

@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    order_number: str = ""
    reply: str = ""

def _addresses(message, key):
    return [address.casefold() for _, address in getaddresses([str(value) for value in message.get_all(key, [])]) if address]

def parse_message(provider, remote_id, thread_id, raw, mailbox, received_at=None):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    senders = _addresses(message, "From")
    sender = senders[0] if len(senders) == 1 else ""
    addresses = _addresses(message, "Reply-To")
    direct = mailbox.casefold() in _addresses(message, "To") and (not addresses or addresses == [sender])
    auth = str(message.get("Authentication-Results", "")).casefold()
    host = auth.split(";", 1)[0].strip()
    domain = sender.rsplit("@", 1)[-1] if sender else ""
    # Require provider-aligned DMARC; ambiguous or missing verdicts are reviewed.
    dmarc = re.search(r"\bdmarc=pass\b[^;]*\bheader\.from=([a-z0-9.-]+)", auth)
    authenticated = bool(EMAIL_RE.fullmatch(sender or "") and host in TRUSTED_AUTH.get(provider, set()) and dmarc and dmarc.group(1) == domain)
    automatic = (
        str(message.get("Auto-Submitted", "no")).lower() != "no"
        or bool(message.get("List-Id") or message.get("List-Unsubscribe") or message.get("X-Autoreply") or message.get("X-Autorespond"))
        or str(message.get("Precedence", "")).lower() in {"bulk", "list", "junk"}
        or bool(re.search(r"(?:no[-_.]?reply|mailer-daemon|postmaster|do[-_.]?not[-_.]?reply)@", sender, re.I))
        or sender in {mailbox.casefold(), os.getenv("SUPPORT_ZOHO_ADDRESS", "").casefold(), os.getenv("SUPPORT_GMAIL_ADDRESS", "").casefold()}
        or message.get_content_type() == "multipart/report"
    )
    attachment = any(part.get_content_disposition() == "attachment" for part in message.walk())
    preferred = message.get_body(preferencelist=("plain", "html"))
    body = ""
    if preferred:
        try:
            body = preferred.get_content() or ""
            if preferred.get_content_type() == "text/html":
                html = HTMLText(); html.feed(body); body = " ".join(html.parts)
        except (ValueError, TypeError, LookupError, UnicodeError):
            body = ""
    body = re.split(r"\n(?:On .+ wrote:|From:|-----Original Message-----)", body, maxsplit=1, flags=re.I)[0]
    body = "\n".join(line for line in body.splitlines() if not line.startswith(">"))[:12000]
    message_id = str(message.get("Message-ID", "")).strip()
    if not re.fullmatch(r"<[^<>\s]{1,500}>", message_id): message_id = ""
    references = str(message.get("References", ""))[:1500]
    return Incoming(provider, remote_id, thread_id, sender, str(message.get("Subject", ""))[:500], body,
                    message_id, references, authenticated, automatic, attachment, bool(direct),
                    bool(message.get("In-Reply-To") or message.get("References")), received_at)

def precheck(email):
    text = email.subject + "\n" + email.body
    if email.automatic:
        return Decision("ignore", "automated_or_bulk")
    if email.provider == "gmail" and not (SUPPORT_RE.search(text) or AMENDMENT_RE.search(text)):
        return Decision("ignore", "not_customer_support")
    if not email.authenticated or not email.direct:
        return Decision("escalate", "sender_verification")
    if email.attachment:
        return Decision("escalate", "attachment")
    if AMENDMENT_RE.search(text):
        if email.has_prior_thread:
            return Decision("escalate", "contact_amendment_requested")
        return Decision("send_escalate", "contact_amendment_requested", "",
            "Hi,\n\nThanks for reaching out to Mumchies! We have received your request to update your order contact or delivery details and have passed it to our team for review. Please note that changes are not confirmed and may not be possible once an order has been dispatched. If you have not already provided it, please reply with your order number.\n\nWarm regards,\nTeam Mumchies")
    if EXCEPTION_RE.search(text):
        return Decision("escalate", "complaint_or_action_requested")
    if email.has_prior_thread:
        return Decision("escalate", "customer_follow_up")
    if not ROUTINE_RE.search(text):
        return Decision("escalate", "unclassified")
    return None

def order_numbers(email):
    return sorted(set(ORDER_RE.findall(email.subject + "\n" + email.body)))

# Only explicit contact details or common signature formats are used as hints.
# A name or phone number is never treated as proof of mailbox ownership.
PHONE_PATTERN = r"(?:\+91[\s-]*|91[\s-]*|0[\s-]*)?[6-9](?:[\s-]?\d){9}"
PHONE_LABEL = re.compile(r"\b(?:mobile|phone|contact|whatsapp)(?:\s+(?:number|no\.?))?\s*(?:is\s+|[:=\-]\s*)?(" + PHONE_PATTERN + r")(?![\d\s-]*\d)", re.I)
PHONE_LINE = re.compile(r"^\s*(" + PHONE_PATTERN + r")\s*$", re.M)
NAME_LABEL = re.compile(r"(?:^|\b)(?:my name is|customer name|registered name|name on (?:the )?order)\s*[:=\-]?\s*([^\n,.;!?]{2,80})", re.I | re.M)
NAME_LINE = re.compile(r"^\s*name\s*[:=\-]\s*([^\n,.;!?]{2,80})\s*$", re.I | re.M)
SIGNATURE = re.compile(r"(?:^|\n)\s*(?:thanks|thank you|regards|warm regards|best regards|sincerely)[,!\s]*\n\s*([^\n,.;!?]{2,80})", re.I)

def normalize_phone(value):
    if not value or not re.fullmatch(r"[\d+\s().-]+", str(value)):
        return ""
    digits = re.sub(r"\D", "", str(value))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return "+91" + digits if re.fullmatch(r"[6-9]\d{9}", digits) else ""

def normalize_name(value):
    words = str(value or "").strip().split()
    if not 2 <= len(words) <= 5 or any(not all(c.isalpha() or c in "'’-" for c in word) for word in words):
        return ""
    return " ".join(words).casefold()

def contact_hints(email):
    text = email.subject + "\n" + email.body
    phones = {normalize_phone(m.group(1)) for rule in (PHONE_LABEL, PHONE_LINE) for m in rule.finditer(text)}
    names = {normalize_name(re.split(r"\s+(?:and\s+)?(?:phone|mobile|contact|whatsapp|order)\b",m.group(1),maxsplit=1,flags=re.I)[0]) for rule in (NAME_LABEL, NAME_LINE, SIGNATURE) for m in rule.finditer(text)}
    return sorted(phones - {""}), sorted(names - {""})

def order_contact_match(order, phones, names):
    addresses = [order.get("shippingAddress") or {}, order.get("billingAddress") or {}]
    order_phones = {normalize_phone(order.get("phone"))} | {normalize_phone(a.get("phone")) for a in addresses}
    order_names = {normalize_name(a.get("name")) for a in addresses}
    return (not phones or set(phones).issubset(order_phones)) and (not names or set(names).issubset(order_names))

def eligible_orders(email, rows):
    numbers = order_numbers(email)
    exact = [row for row in rows if str(row.get("email") or "").strip().casefold() == email.sender
             and (not numbers or str(row.get("name", "")).lstrip("#") in numbers)]
    if len(numbers) > 1:
        return []
    if numbers:
        return exact
    phones, names = contact_hints(email)
    if phones or names:
        exact = [row for row in exact if order_contact_match(row, phones, names)]
    return exact

def pending_orders(rows, now):
    pending = []
    for row in rows:
        created = _when(row.get("createdAt"))
        if not created or not created.tzinfo or not now - timedelta(days=30) <= created <= now or row.get("cancelledAt"):
            continue
        fulfillments = [f for f in row.get("fulfillments", []) if f.get("status") != "CANCELLED"]
        # Only a fully fulfilled order with all active shipments confirmed delivered is excluded.
        if row.get("displayFulfillmentStatus") == "FULFILLED" and fulfillments and all(
            f.get("displayStatus") == "DELIVERED" and f.get("status") == "SUCCESS" for f in fulfillments):
            continue
        pending.append(row)
    return pending

def pick_order(email, rows, has_next, now=None):
    if has_next:
        return None
    exact = eligible_orders(email, rows)
    if len(exact) == 1:
        return exact[0]
    if not order_numbers(email):
        pending = pending_orders(exact, now or datetime.now(timezone.utc))
        if len(pending) == 1:
            return pending[0]
    return None

def ask_order_number():
    return Decision("send", "clarify_order_number", "", 
        "Hi,\n\nThanks for reaching out to Mumchies!\n\nCould you please reply with your order number (for example, #123456)? This will help us identify the correct order and share its latest tracking details.\n\nWarm regards,\nTeam Mumchies")

def ask_order_details():
    return Decision("send", "clarify_order_details", "",
        "Hi,\n\nThanks for reaching out to Mumchies!\n\nWe could not identify your order from the information available. Could you please reply with your order number and/or the mobile number entered when placing your order? This will help us locate it and assist you.\n\nWarm regards,\nTeam Mumchies")

def safe_url(value):
    if not isinstance(value, str) or len(value) > 1500: return ""
    try:
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password: return ""
        if any(c.isspace() for c in value): return ""
        return value
    except ValueError:
        return ""

def _when(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None

def decide(email, order, now=None):
    reason = precheck(email)
    if reason: return reason
    if not order: return Decision("escalate", "order_not_uniquely_verified")
    number = str(order.get("name") or "")
    if not re.fullmatch(r"#[0-9]{4,10}", number): return Decision("escalate", "unrecognized_order_name")
    if str(order.get("email") or "").casefold() != email.sender:
        return Decision("escalate", "sender_does_not_match")
    now = now or datetime.now(timezone.utc)
    if order.get("cancelledAt"):
        return Decision("escalate", "cancelled_order", number)
    fulfillment_status = str(order.get("displayFulfillmentStatus", ""))
    fulfillments = [f for f in order.get("fulfillments", []) if f.get("status") != "CANCELLED"]
    if fulfillment_status in {"UNFULFILLED", "UNSHIPPED"} and not fulfillments:
        created = _when(order.get("createdAt"))
        if not created or created.tzinfo is None or now - created > timedelta(days=3):
            return Decision("escalate", "unfulfilled_aged_order", number)
        message = f"Your order {number} is currently awaiting fulfillment. We'll share the tracking details once they become available."
    elif fulfillment_status == "FULFILLED" and len(fulfillments) == 1:
        fulfillment = fulfillments[0]
        status = fulfillment.get("displayStatus")
        if status in ERROR_STATES or fulfillment.get("status") != "SUCCESS":
            return Decision("escalate", "delivery_exception", number)
        entries = fulfillment.get("trackingInfo") or []
        if len(entries) != 1:
            return Decision("escalate", "missing_or_multiple_tracking", number)
        tracking = entries[0]
        url = safe_url(tracking.get("url"))
        awb = str(tracking.get("number") or "")
        courier = str(tracking.get("company") or "")
        if not url or not re.fullmatch(r"[A-Za-z0-9 /-]{3,100}", awb) or not re.fullmatch(r"[\w .&()/-]{1,100}", courier):
            return Decision("escalate", "missing_tracking_details", number)
        text = email.subject + "\n" + email.body
        if status == "DELIVERED" and re.search(r"not received|haven.t received|have not received|still waiting", text, re.I):
            return Decision("escalate", "delivered_not_received", number)
        if status in SHIP_STATES:
            message = f"Our latest order update shows your order {number} as {SHIP_STATES[status]}."
        elif status in {"CONFIRMED", "LABEL_PRINTED", "LABEL_PURCHASED", "MARKED_AS_FULFILLED", "FULFILLED", "SUBMITTED"}:
            message = f"Tracking details are available for order {number}. Our tracking records do not yet show a confirmed in-transit or delivery update."
        else:
            return Decision("escalate", "unclear_fulfillment_status", number)
        eta = _when(fulfillment.get("estimatedDeliveryAt"))
        if eta and eta.tzinfo and eta < now and status != "DELIVERED":
            return Decision("escalate", "past_estimated_delivery", number)
        created = _when(order.get("createdAt"))
        if created and created.tzinfo and now - created > timedelta(days=14) and status != "DELIVERED":
            return Decision("escalate", "aged_undelivered_order", number)
        if eta and eta.tzinfo and eta >= now and status != "DELIVERED":
            from zoneinfo import ZoneInfo
            message += "\nEstimated delivery: " + eta.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y") + " (subject to carrier updates)."
        if not eta and status != "DELIVERED":
            message += "\nA confirmed estimated delivery date is not available yet; please refer to the tracking link for courier updates."
        message += f"\n\nCourier: {courier}\nTracking number: {awb}\nTrack your order: {url}"
    else:
        return Decision("escalate", "partial_or_ambiguous_fulfillment", number)
    return Decision("send", "verified_shopify_status", number, "Hi,\n\nThanks for reaching out to Mumchies!\n\n" + message + "\n\nWarm regards,\nTeam Mumchies")
