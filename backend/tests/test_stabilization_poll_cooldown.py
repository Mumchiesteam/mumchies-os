from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.models.shiprocket import ShiprocketShipment
from app.models.ndr import NDRCase
from app.models.shipment_poll import ShipmentPollAttempt, ShipmentPollRun
from app.services import shipment_poller

def test_missing_tracking_cooldown(monkeypatch):
    engine = create_engine("sqlite://")
    for model in (ShiprocketShipment, NDRCase, ShipmentPollRun, ShipmentPollAttempt):
        model.__table__.create(engine)
    monkeypatch.setattr(shipment_poller, "shipment_poll_eligible", lambda row: True)
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        db.add(ShipmentPollRun(run_id="run", started_at=now, status="completed"))
        for order, provider, awb in [("1","delhivery","A"),("2","delhivery","B"),("3","shiprocket","A"),("4","delhivery","C")]:
            db.add(ShiprocketShipment(order_id=order, provider=provider, awb=awb))
        for ident, awb, age in [("a","A",2),("b","B",25)]:
            db.add(ShipmentPollAttempt(id=ident, run_id="run", order_id="1", provider="delhivery", awb_reference=awb, attempted_at=now-timedelta(hours=age), result="failure", error_summary="Delhivery did not return tracking data for this waybill."))
        db.commit()
        assert {row.order_id for row in shipment_poller.eligible_shipments(db, batch_size=10)} == {"2","3","4"}
