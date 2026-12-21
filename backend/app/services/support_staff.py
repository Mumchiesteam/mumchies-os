"""One explicit staff response per inbound message. Never replay an uncertain send."""
import asyncio
from datetime import timedelta, timezone
from sqlalchemy import select, update
from app.models.customer_support import SupportMessage as Message
from app.services.customer_support_mail import Item
from app.services.customer_support_policy import EMAIL_RE


def reserve(sessions, box, now):
    with sessions() as db:
        db.execute(update(Message).where(Message.provider==box.provider,
            Message.reply_state=="sending", Message.reply_at<now-timedelta(minutes=10)
        ).values(reply_state="uncertain",reply_at=now))
        row=db.scalar(select(Message).where(Message.provider==box.provider,
            Message.status=="open", Message.reply_state=="queued"
        ).order_by(Message.reply_at).limit(1).with_for_update(skip_locked=True))
        if row is None:
            db.commit()
            return None
        data={key:getattr(row,key) for key in ("id","mailbox","sender","remote_id","thread_id","created_at","reply_body","ack_at","reply_at")}
        row.reply_state="sending"
        row.reply_at=now
        db.commit()
        return data


def finish(sessions, mid, result, now):
    with sessions() as db:
        db.execute(update(Message).where(Message.id==mid,Message.reply_state=="sending")
                   .values(reply_state=result,reply_at=now,updated_at=now))
        db.commit()


async def deliver(box, data, now):
    received=data["created_at"].replace(tzinfo=timezone.utc)
    if (data["mailbox"]!=box.mailbox or not EMAIL_RE.fullmatch(data["sender"] or "")
        or data["reply_at"].replace(tzinfo=timezone.utc)<now-timedelta(minutes=30)
        or received<=now-timedelta(days=10) or not data["reply_body"]):
        return "blocked"
    item=Item(data["remote_id"],data["thread_id"],received)
    email=await box.read(item)
    if (email.sender!=data["sender"] or email.fingerprint!=data["id"]
        or email.thread_id!=item.thread_id or email.automatic or not email.direct):
        return "blocked"
    # A recorded acknowledgement can be followed by a staff response.
    cutoff=received-timedelta(seconds=1)
    if box.provider=="gmail":
        if not email.message_id:
            return "blocked"
        thread=await box.request("GET","/threads/"+item.thread_id,params={"format":"metadata"})
        if not any(m["id"]==item.remote_id for m in thread["messages"]):
            return "blocked"
        for msg in thread["messages"]:
            if msg["id"]==item.remote_id or int(msg["internalDate"])<received.timestamp()*1000:
                continue
            if ("SENT" in msg.get("labelIds",[]) and data["ack_at"] and
                int(msg["internalDate"])<=data["ack_at"].replace(tzinfo=timezone.utc).timestamp()*1000):
                continue
            return "check_thread"
    else:
        from copy import copy
        folders=await box.request("GET",f"/accounts/{box.account_id}/folders")
        sent=copy(box)
        sent.folder_id=next(str(f["folderId"]) for f in folders if f["folderName"].lower()=="sent")
        # Read all Sent items without a responded-only filter.
        for page in range(4):
            rows=await sent.request("GET",f"/accounts/{box.account_id}/messages/view",
                params={"folderId":sent.folder_id,"start":page*100+1,"limit":100,
                        "status":"all","sortBy":"date","sortorder":"false"}) or []
            for row in rows:
                stamp=int(row["receivedTime"])/1000
                if stamp<cutoff.timestamp():
                    continue
                if data["ack_at"] and stamp<=data["ack_at"].replace(tzinfo=timezone.utc).timestamp():
                    continue
                if str(row.get("threadId"))==item.thread_id or email.sender in str(row.get("toAddress","")).casefold():
                    return "check_thread"
            if len(rows)<100 or int(rows[-1]["receivedTime"])/1000<cutoff.timestamp():
                break
        else:
            return "blocked"
        if any(other.thread_id==item.thread_id and other.remote_id!=item.remote_id and other.received_at>=received
               for other in await box.list_messages(cutoff)):
            return "check_thread"
    try:
        await box.reply(email,data["reply_body"])
    except Exception:
        return "uncertain"
    return "sent"


async def drain(box,sessions,clock):
    for _ in range(5):
        data=await asyncio.to_thread(reserve,sessions,box,clock())
        if data is None:
            return
        try:
            result=await deliver(box,data,clock())
        except Exception:
            result="blocked"
        await asyncio.to_thread(finish,sessions,data["id"],result,clock())
