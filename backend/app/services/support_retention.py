"""OS-only retention and one-time triage. No mailbox writes."""
from datetime import timedelta
import re

from sqlalchemy import delete, select, update, func, or_
from app.models.customer_support import SupportMessage as Message, SupportState
from app.services.customer_support_policy import NOTICE_SUBJECTS, NO_ACTION_SENDERS

RETENTION = timedelta(days=10)
TRIAGE_KEY = "notice_triage_v1"
COURIER_TRIAGE_KEY = "courier_sender_triage_v1"


def maintain_queue(sessions, instant):
    with sessions() as db:
        expired = select(Message.id).where(
            Message.created_at <= instant - RETENTION, Message.status != "sending"
        ).order_by(Message.created_at).limit(500)
        db.execute(delete(Message).where(Message.id.in_(expired))
                   .execution_options(synchronize_session=False))
        if not db.get(SupportState, COURIER_TRIAGE_KEY):
            db.execute(update(Message).where(
                Message.status == "open", func.lower(Message.sender).in_(NO_ACTION_SENDERS),
                or_(Message.reply_state.is_(None), Message.reply_state.notin_(("queued", "sending")))
            ).values(status="no_action_required", reason="courier_notification",
                     resolved_by="Mumchies OS", resolution="Courier notification — no action required",
                     updated_at=instant))
            db.add(SupportState(key=COURIER_TRIAGE_KEY, value="done", updated_at=instant))
        if not db.get(SupportState, TRIAGE_KEY):
            notices = db.scalars(select(Message).where(
                Message.status == "open", Message.sender.in_(tuple(NOTICE_SUBJECTS))
            ).limit(100).with_for_update())
            for row in notices:
                if re.fullmatch(NOTICE_SUBJECTS[row.sender], (row.subject or "").strip(), re.I):
                    row.status = "no_action_required"
                    row.resolved_by = "Mumchies OS"
                    row.resolution = "Business notification"
                    row.updated_at = instant
            db.add(SupportState(key=TRIAGE_KEY, value="done", updated_at=instant))
        db.commit()
