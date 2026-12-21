"""One-off inbox reconciliation. No send, mailbox mutation or cursor change."""
from datetime import datetime, timezone
import re
import asyncio
from sqlalchemy import select
from app.services.customer_support_policy import precheck, support_intent, Decision, NOTICE_SUBJECTS
from app.services.customer_support_mail import Item
from app.models.customer_support import SupportMessage

START = datetime(2026,12,19,8,17,tzinfo=timezone.utc)
END = datetime(2026,12,21,8,17,tzinfo=timezone.utc)
OLDER = datetime(2026,12,17,14,50,tzinfo=timezone.utc)


async def zoho_rows(box, folder, recipients=None):
    items = []
    for page in range(6):
        rows = await box.request("GET", f"/accounts/{box.account_id}/messages/view",
            params={"folderId":folder,"start":page*100+1,"limit":100,"status":"all",
                    "sortBy":"date","sortorder":"false"}) or []
        for row in rows:
            received = datetime.fromtimestamp(int(row["receivedTime"])/1000, timezone.utc)
            if received < OLDER:
                return items
            if received < END:
                if recipients is not None:
                    recipients[str(row["messageId"])]=str(row.get("toAddress") or "").casefold()
                items.append(Item(str(row["messageId"]),str(row.get("threadId") or row["messageId"]),received))
        if len(rows)<100:
            return items
    raise ValueError("incomplete listing")


async def gmail_rows(box):
    rows = []
    token = None
    for _ in range(6):
        params = {"q":f'after:{int(START.timestamp())-1} before:{int(END.timestamp())} in:inbox -(from:store+65300856910@t.shopifyemail.com subject:"placed by")',
                  "maxResults":100}
        if token:
            params["pageToken"]=token
        data=await box.request("GET","/messages",params=params)
        rows.extend(Item(m["id"],m["threadId"],START) for m in data.get("messages",[]))
        token=data.get("nextPageToken")
        if not token:
            return rows
    raise ValueError("incomplete listing")


def candidate(email):
    if not email.received_at or email.received_at >= END:
        return False
    if email.received_at < START:
        return email.received_at >= OLDER and bool(re.search(r"\b332883\b",email.subject)) and not email.automatic
    decision = precheck(email)
    if decision and decision.action=="ignore":
        return False
    return support_intent(email)=="customer" or bool(re.search(
        r"\b(order|parcel|refund|deliver\w*|tracking|dispatch|laddu|payment|product|shipment|received|ladoo)\b",
        email.subject+" "+email.body[:500],re.I))


async def review(box, sessions, claim, get_state, set_state):
    key="support_recheck_dec21_"+box.provider
    if await asyncio.to_thread(get_state,key):
        return
    recipients = {}
    sent = None
    if box.provider=="zoho":
        rows=await zoho_rows(box,box.folder_id)
        try:
            folders=await box.request("GET",f"/accounts/{box.account_id}/folders")
            folder=next(str(f["folderId"]) for f in folders if f["folderName"].lower()=="sent")
            sent=await zoho_rows(box,folder,recipients)
        except Exception:
            sent=None
    else:
        rows=await gmail_rows(box)
    def existing():
        with sessions() as db:
            for entry in db.scalars(select(SupportMessage).where(
                    SupportMessage.provider==box.provider, SupportMessage.status=="open",
                    SupportMessage.reason.like("historical%"), SupportMessage.sender.in_(tuple(NOTICE_SUBJECTS))
                    ).with_for_update()):
                if re.fullmatch(NOTICE_SUBJECTS[entry.sender], entry.subject or "", re.I):
                    entry.status="no_action_required"
                    entry.resolution="Business notification"
                    entry.resolved_by="Mumchies OS"
                    entry.updated_at=datetime.now(timezone.utc)
            db.commit()
            if sent is not None:
                buyers=list(db.scalars(select(SupportMessage).where(
                    SupportMessage.provider==box.provider, SupportMessage.reason.like("historical%"),
                    SupportMessage.status=="open")))
                matches=sum(any((row.sender or " ").casefold() in recipients[s.remote_id]
                                and s.received_at>=row.created_at for s in sent) for row in buyers)
                return set(db.scalars(select(SupportMessage.remote_id).where(
                    SupportMessage.provider==box.provider,SupportMessage.status!="ignored"))),matches
            return set(db.scalars(select(SupportMessage.remote_id).where(SupportMessage.provider==box.provider, SupportMessage.status!="ignored"))),0
    known,matches=await asyncio.to_thread(existing)
    examined=matched=replies=errors=0
    failure=""
    for item in rows:
        if item.remote_id in known or item.received_at < START:
            continue
        try:
            email=await box.read(item)
            examined+=1
            if not candidate(email):
                continue
            matched+=1
            try:
                if box.provider=="gmail":
                    replied=await box.has_human_reply(item)
                else:
                    replied=None if sent is None else any(s.thread_id==item.thread_id and s.received_at>=item.received_at for s in sent)
            except Exception:
                replied=None
            if replied:
                replies+=1
            reason=("historical_check_sent" if replied is None else
                    "historical_reply_found_verify" if replied else "historical_no_thread_reply_found")
            await asyncio.to_thread(claim,box.mailbox,email,Decision("escalate",reason))
        except Exception:
            errors+=1
            failure=item.received_at.isoformat()
    summary=f"failure={failure} recipient_matches={matches} addresses={sum(bool(s) for s in recipients.values())} listed={sum(row.received_at>=START for row in rows)} examined={examined} matched={matched} sent_matches={replies} errors={errors} sent_folder={len(sent) if sent is not None else 'thread_or_unknown'}"
    await asyncio.to_thread(set_state,key,summary)
