from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
import json
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from app.api.routes import courier_performance as cp
from app.api.routes.courier_issues import router as issues
from app.db.session import get_db


def test_courier_round_trip():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    for table in [cp.S, cp.O, cp.E, cp.N, cp.CourierIssue]:
        table.__table__.create(engine)
    app = FastAPI()
    app.include_router(cp.router)
    app.include_router(issues)

    def session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = session

    @app.middleware("http")
    async def auth(req: Request, nxt):
        req.state.auth_user = SimpleNamespace(
            username="tester", role=req.headers.get("role", "admin")
        )
        return await nxt(req)

    c = TestClient(app)
    url = "/courier-performance"
    raw = b"AWB No,Order ID,Courier Name,Shipment Status,Delivery Date,COD Amount,COD Remitted,Shipping Charges\n001234,ORD1,X,Delivered,24-12-2026,401,400,55.50\n"
    params = dict(name="billing.csv", source="Shiprocket")
    inspect = c.post(url + "/file", params=params, content=raw).json()
    assert len(inspect["suggested"]) == 8, inspect
    params["columns"] = json.dumps(inspect["suggested"])
    assert (
        c.post(
            url + "/file", params=params, content=raw, headers={"role": "operator"}
        ).status_code
        == 403
    )
    assert c.post(url + "/file", params=params, content=raw).json()["count"] == 1
    assert c.post(url + "/file", params=params, content=raw).status_code == 409
    assert (
        c.post(
            url + "/file",
            params=params,
            content=raw + b"0002,ORD2,X,Delivered,bad,1,2,3\n",
        ).status_code
        == 422
    )
    assert c.get(url + "/batches/1").content == raw
    assert c.get(url + "/batches/1", headers={"role": "operator"}).status_code == 403
    assert c.get(url + "/entries").json()[0]["fields"]["awb"] == "001234"
    assert c.put(url + "/batches/1?active=false").is_success
    assert not c.get(url + "/entries").json()
    assert c.put(url + "/batches/1?active=true").is_success
    assert len(c.get(url + "/batches").json()) == 1
    book = Workbook()
    book.active.append(["AWB", "Pickup date", "NDR", "COD amount"])
    book.active.append(["0001", datetime(2026, 12, 1), 0, 399])
    buf = BytesIO()
    book.save(buf)
    params.update(
        name="daily.xlsx", columns=json.dumps(dict(awb=0, pickup=1, ndr=2, cod=3))
    )
    assert c.post(url + "/file", params=params, content=buf.getvalue()).is_success
    assert (
        c.get(url + "/entries?after=1")
        .json()[0]["fields"]["pickup"]
        .startswith("2026-12-01")
    )
    assert c.post(
        url + "/entry?source=Shadowfax", json=dict(awb="new-1", status="booked")
    ).is_success
    with Session(engine) as db:
        t = datetime(2026, 12, 1, 19, tzinfo=timezone.utc)
        db.add(
            cp.S(
                order_id="1",
                awb="001234",
                provider="shiprocket",
                booked_at=t,
                booking_freight=55,
                ndr_reason="Failed",
            )
        )
        db.add(
            cp.O(
                order_id="1",
                order_number="ORD1",
                payment_type="partial_cod",
                updated_at=t,
            )
        )
        db.add(
            cp.E(
                id="ev",
                order_id="1",
                awb="001234",
                provider="shiprocket",
                normalized_status="picked_up",
                provider_event_at=t,
                recorded_at=t,
                source="test",
                deduplication_key="ev1",
            )
        )
        db.commit()
    ship = c.get(url + "/os").json()[0]
    assert (
        ship["order"] == "ORD1"
        and ship["pickup"].startswith("2026-12-02")
        and ship["quote"] == 55
    )
    assert (
        c.get(url + "/events?awb=001234&source=Shiprocket").json()[0]["status"]
        == "picked_up"
    )
    data = dict(
        awb="001234",
        courier="Shiprocket",
        issue_type="Replacement Shipment",
        raised_by="Ops",
        date_raised="2026-12-02",
        notes="Replacement AWB: 0001",
    )
    assert c.post("/courier-issues", json=data).is_success
    assert c.get(url + "/actions").json()[0]["notes"] == data["notes"]
    assert c.put(
        "/courier-issues/1",
        json={**data, "status": "closed", "closure_date": "2026-12-03"},
    ).is_success
    assert c.get(url + "/actions").json()[0]["status"] == "closed"


def test_template_detects_all_fields():
    raw = (
        b"AWB,Order ID,Shiprocket partner,Booking date,Shipment status,Status updated,"
        b"Pickup date,Promised date,Delivery date,Exception reason,NDR recorded,"
        b"Pickup scan failed,Total billed,Payment mode,Expected COD,Total remitted,UTR / reference\n"
    )
    plan = cp.parse(raw, "template.csv", 0, 1, None)
    assert plan["suggested"] == {k: i for i, k in enumerate(cp.FIELDS)}
