from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from app.core.identity import current_user
from app.db.session import get_db
from app.models.customer_support import SupportMessage, SupportState

router = APIRouter(prefix="/customer-support", tags=["customer-support"])

def allowed(request: Request):
    return current_user(request)

def public(row):
    result = {"auto_reply_body": getattr(row, "auto_reply_body", None)}
    if not result["auto_reply_body"] and (row.status == "auto_replied" or getattr(row, "ack_at", None)):
        from app.services.customer_support_policy import ask_how_to_help, shopping_help, customer_ack
        if row.reason == "clarify_support_intent":
            result["template_preview"] = ask_how_to_help().reply
        elif row.reason == "ordering_help":
            result["template_preview"] = shopping_help("How to place order").reply
        elif row.reason == "unclassified" and row.ack_at:
            result["template_preview"] = customer_ack(row.reason).reply
    return {**result, **{key:getattr(row,key) for key in ("id","provider","remote_id","thread_id","mailbox","sender","subject","excerpt","order_number","reason",
            "status","created_at","updated_at","resolved_by","resolution","reply_body","reply_state","reply_at","reply_by","ack_at")}}

@router.get("")
def queue(request: Request, status: str="open", page: int=1, db: Session=Depends(get_db)):
    allowed(request)
    if status not in {"open","no_action_required","resolved","auto_replied","would_send"} or not 1<=page<=100000: raise HTTPException(422, "Invalid queue filter.")
    counts=dict(db.execute(select(SupportMessage.status,func.count()).group_by(SupportMessage.status)).all())
    rows=db.scalars(select(SupportMessage).where(SupportMessage.status==status).order_by(SupportMessage.created_at.asc() if status=="open" else SupportMessage.created_at.desc()).offset((page-1)*50).limit(50)).all()
    states={}
    for key in ("health_zoho","health_gmail","digest_health","worker_health"):
        item=db.get(SupportState,key)
        states[key]={"value":item.value,"time":item.updated_at} if item else {"value":"not_connected","time":None}
    worker_mode=db.get(SupportState,"worker_mode")
    heartbeat=db.get(SupportState,"worker_health")
    if heartbeat and heartbeat.updated_at.replace(tzinfo=timezone.utc)<datetime.now(timezone.utc)-timedelta(minutes=15):
        states["worker_health"]["value"]="stale"
    return {"mode":worker_mode.value if worker_mode else "off","counts":counts,"items":[public(row) for row in rows],"health":states,"page_size":50}

class Resolve(BaseModel):
    note: str=Field(min_length=1,max_length=2000)

@router.post("/{message_id}/resolve")
def resolve(message_id: str, body: Resolve, request: Request, db: Session=Depends(get_db)):
    user=allowed(request)
    row=db.get(SupportMessage,message_id,with_for_update=True)
    if row is None: raise HTTPException(404,"Support item not found.")
    check_pending(row)
    if row.status!="open": raise HTTPException(409,"Support item is no longer open.")
    if not body.note.strip(): raise HTTPException(422,"Resolution notes are required.")
    row.resolution=body.note.strip(); row.resolved_by=user.display_name
    row.status="resolved"; row.updated_at=datetime.now(timezone.utc)
    db.commit()
    return public(row)

@router.post("/{message_id}/no-action")
@router.post("/{message_id}/restore")
def move(message_id: str, request: Request, db: Session=Depends(get_db)):
    user = allowed(request)
    restore = request.url.path.endswith("/restore")
    expected = "no_action_required" if restore else "open"
    row = db.get(SupportMessage, message_id, with_for_update=True)
    if row is None:
        raise HTTPException(404, "Support item not found.")
    check_pending(row)
    if row.status != expected:
        raise HTTPException(409, "This item has already moved. Refresh the queue.")
    row.status = "open" if restore else "no_action_required"
    row.updated_at = datetime.now(timezone.utc)
    row.resolved_by = None if restore else user.display_name
    row.resolution = None if restore else "No action required"
    db.commit()
    return public(row)

def check_pending(row):
    if row.reply_state in ("queued","sending"):
        raise HTTPException(409, "A reply is pending. Refresh before changing this case.")

class StaffReply(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    confirmed: bool

    class Config:
        extra = "forbid"

@router.post("/{message_id}/reply", status_code=202)
def reply(message_id: str, body: StaffReply, request: Request, db: Session=Depends(get_db)):
    from app.services.customer_support_policy import EMAIL_RE
    user = allowed(request)
    row = db.get(SupportMessage, message_id, with_for_update=True)
    if row is None:
        raise HTTPException(404, "Support item not found.")
    if row.status != "open" or row.reply_state or row.reason=="send_outcome_uncertain":
        raise HTTPException(409, "Check the original mailbox and refresh this case before replying.")
    if not body.confirmed or not body.body.strip() or "[" in body.body or not EMAIL_RE.fullmatch(row.sender or ""):
        raise HTTPException(422, "Check the recipient and reply text.")
    instant=datetime.now(timezone.utc)
    worker=db.get(SupportState,"worker_mode")
    health=db.get(SupportState,"health_"+row.provider)
    if (not worker or worker.value!="live" or not health or health.value!="ok" or
        health.updated_at.replace(tzinfo=timezone.utc)<instant-timedelta(minutes=15) or
        row.created_at.replace(tzinfo=timezone.utc)<=instant-timedelta(days=10)+timedelta(minutes=20)):
        raise HTTPException(409,"Mailbox unavailable or case expiring. Reply in the original mailbox.")
    row.reply_body=body.body.strip()
    row.reply_by=user.display_name
    row.reply_at=row.updated_at=instant
    row.reply_state="queued"
    db.commit()
    return public(row)
