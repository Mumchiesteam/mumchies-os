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
    return {key:getattr(row,key) for key in ("id","provider","remote_id","thread_id","mailbox","sender","subject","excerpt","order_number","reason",
            "status","created_at","updated_at","resolved_by","resolution")}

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
    if row.status != expected:
        raise HTTPException(409, "This item has already moved. Refresh the queue.")
    row.status = "open" if restore else "no_action_required"
    row.updated_at = datetime.now(timezone.utc)
    row.resolved_by = None if restore else user.display_name
    row.resolution = None if restore else "No action required"
    db.commit()
    return public(row)
