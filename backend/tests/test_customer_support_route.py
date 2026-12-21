import unittest
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api.routes import customer_support as route
from app.models.customer_support import SupportMessage, SupportState
from app.db.session import get_db

class SupportQueueTests(unittest.TestCase):
    def setUp(self):
        engine=create_engine("sqlite://",connect_args={"check_same_thread":False},poolclass=StaticPool)
        self.engine=engine
        SupportMessage.__table__.create(engine);SupportState.__table__.create(engine)
        sessions=sessionmaker(bind=engine)
        instant=datetime.now(timezone.utc)
        with sessions() as db:
            db.add(SupportMessage(id="1",provider="zoho",remote_id="100",thread_id="200",mailbox="support@example.org",
              sender="customer@example.com",subject="Tracking question",excerpt="Where is my parcel?",order_number="#333123",
              reason="missing_tracking_details",status="open",created_at=instant,updated_at=instant))
            db.commit()
        def db_override():
            with sessions() as db: yield db
        app=FastAPI();app.include_router(route.router)
        app.dependency_overrides[get_db]=db_override
        self.client=TestClient(app)
    def tearDown(self):
        self.client.close();self.engine.dispose()

    def test_open_queue_and_resolve(self):
        with patch.object(route,"current_user",return_value=SimpleNamespace(role="admin",display_name="Test operator")):
            result=self.client.get("/customer-support")
            self.assertEqual(result.status_code,200)
            self.assertEqual(result.json()["counts"]["open"],1)
            self.assertEqual(result.json()["items"][0]["reason"],"missing_tracking_details")
            self.assertEqual(self.client.post("/customer-support/1/resolve",json={"note":" "}).status_code,422)
            result=self.client.post("/customer-support/1/resolve",json={"note":"Confirmed tracking in Shopify and replied in original mailbox."})
            self.assertEqual(result.status_code,200)
            self.assertEqual(result.json()["status"],"resolved")
            self.assertEqual(result.json()["resolved_by"],"Test operator")
            self.assertEqual(self.client.get("/customer-support").json()["items"],[])
            self.assertEqual(self.client.post("/customer-support/1/resolve",json={"note":"Again"}).status_code,409)

    def test_operator_queue_and_reversible_triage(self):
        with patch.object(route,"current_user",return_value=SimpleNamespace(role="operator",display_name="Operator")):
            path="/customer-support/1"
            self.assertEqual(self.client.get("/customer-support").status_code,200)
            self.assertEqual(self.client.post(path+"/no-action").status_code,200)
            self.assertEqual(self.client.post(path+"/no-action").status_code,409)
            self.assertEqual(self.client.post(path+"/resolve",json={"note":"stale"}).status_code,409)
            self.assertEqual(self.client.get("/customer-support").json()["items"],[])
            item=self.client.get("/customer-support?status=no_action_required").json()["items"][0]
            self.assertEqual(item["resolved_by"],"Operator")
            self.assertEqual(item["excerpt"],"Where is my parcel?")
            self.assertEqual(self.client.post(path+"/restore").json()["status"],"open")
            self.assertEqual(self.client.post(path+"/restore").status_code,409)
            self.assertEqual(self.client.post(path+"/resolve",json={"note":"Handled"}).status_code,200)
            self.assertEqual(self.client.post(path+"/no-action").status_code,409)

    def test_anonymous_denied(self):
        self.assertEqual(self.client.get("/customer-support").status_code,401)
        for action in ("no-action","restore"):
            self.assertEqual(self.client.post("/customer-support/1/"+action).status_code,401)
