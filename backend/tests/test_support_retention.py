import unittest
from datetime import datetime, timezone, timedelta
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.models.customer_support import SupportMessage as Message, SupportState
from app.services.support_retention import maintain_queue

class RetentionTests(unittest.TestCase):
    def test_existing_courier_open_rows_moved_once(self):
        engine = create_engine("sqlite://")
        Message.__table__.create(engine)
        SupportState.__table__.create(engine)
        sessions = sessionmaker(bind=engine)
        now = datetime.now(timezone.utc)
        with sessions() as db:
            for i, sender in enumerate(["lops_ndr@shiprocket.com", "website.queries@shadowfax.in", "SF360.SUPPORT@SHADOWFAX.IN", "other@shadowfax.in", "sf360.support@shadowfax.in"]):
                db.add(Message(id=str(i), provider="gmail", remote_id=str(i), thread_id=str(i), mailbox="test@example.org", sender=sender, subject="Different subject", reason="test", status="open", reply_state="queued" if i==4 else None, created_at=now, updated_at=now))
            db.commit()
        maintain_queue(sessions, now)
        with sessions() as db:
            self.assertEqual([db.get(Message,str(i)).status for i in range(5)], ["no_action_required"]*3+["open"]*2)
            db.get(Message,"0").status="open"
            db.commit()
        maintain_queue(sessions, now)
        with sessions() as db:
            self.assertEqual(db.get(Message,"0").status,"open")
        engine.dispose()

    def test_boundary_and_restore(self):
        engine = create_engine("sqlite://")
        Message.__table__.create(engine)
        SupportState.__table__.create(engine)
        sessions = sessionmaker(bind=engine)
        now = datetime.now(timezone.utc)
        with sessions() as db:
            for i, days in enumerate([10, 11, 9, 0, 1, 12]):
                db.add(Message(id=str(i), provider="gmail", remote_id=str(i), thread_id=str(i),
                    mailbox="test@example.org", sender="info@net.shiprocket.in" if i == 3 else "test@example.org",
                    subject="Your COD Remittance has been initiated", reason="test",
                    status=["open","resolved","open","open","open","sending"][i],
                    created_at=now-timedelta(days=days), updated_at=now))
            db.commit()
        maintain_queue(sessions, now)
        with sessions() as db:
            self.assertEqual(db.query(Message).count(),4)
            self.assertIsNone(db.get(Message,"0"))
            self.assertIsNone(db.get(Message,"1"))
            self.assertEqual(db.get(Message,"3").status,"no_action_required")
            self.assertEqual(db.get(Message,"4").status,"open")
            db.get(Message,"3").status="open"
            db.commit()
        maintain_queue(sessions, now)
        with sessions() as db:
            self.assertEqual(db.get(Message,"3").status,"open")
        engine.dispose()
