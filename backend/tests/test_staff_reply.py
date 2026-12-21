from datetime import datetime, timezone
from unittest.mock import patch, Mock, AsyncMock
from types import SimpleNamespace
import asyncio
from sqlalchemy.orm import sessionmaker
from app.services.support_staff import drain
from app.models.customer_support import SupportMessage, SupportState
from app.api.routes import customer_support as route
from test_customer_support_policy import message
import test_customer_support_route as base

class StaffTests(base.SupportQueueTests):
    def setUp(self):
        super().setUp()
        self.sessions=sessionmaker(self.engine)
        self.now=datetime.now(timezone.utc)
        self.email=message(provider='zoho',sender="customer@example.com")
        self.path="/customer-support/"+self.email.fingerprint
        self.box=Mock(provider='zoho',mailbox="support@example.org",account_id="123")
        self.box.read=AsyncMock(return_value=self.email)
        self.box.list_messages=AsyncMock(return_value=[])
        self.box.reply=AsyncMock()
        self.box.request=AsyncMock(side_effect=[[{"folderName":"Sent","folderId":"42"}],[]])
        with self.sessions() as db:
            r=db.get(SupportMessage,'1')
            r.id=self.email.fingerprint
            r.remote_id=self.email.remote_id
            r.thread_id=self.email.thread_id
            for k,v in [('worker_mode','live'),('health_zoho','ok'),('health_gmail','ok')]:
                db.add(SupportState(key=k,value=v,updated_at=self.now))
            db.commit()
        user=patch.object(route,"current_user",return_value=SimpleNamespace(role="operator",display_name="Operator"))
        user.start()
        self.addCleanup(user.stop)

    def test_anonymous_denied(self):
        with patch.object(route,'current_user',side_effect=route.HTTPException(401)):
            self.assertEqual(self.send().status_code,401)

    def test_open_queue_and_resolve(self):
        self.assertEqual(self.send().status_code,202)
        self.assertEqual(self.send().status_code,409)
        self.assertEqual(self.client.post(self.path+"/resolve",json={"note":"Done"}).status_code,409)
        self.assertEqual(self.client.post(self.path+"/no-action").status_code,409)
        self.run_worker()
        self.run_worker()
        self.box.reply.assert_awaited_once_with(self.email,"Test response")
        self.assertEqual(self.state(),"sent")
        self.assertEqual(self.send().status_code,409)
        self.assertEqual(self.client.post(self.path+"/resolve",json={"note":"Done"}).status_code,200)

    def test_operator_queue_and_reversible_triage(self):
        for override in ({"body":" "},{"body":"[status]"},{"confirmed":False},{"to":"other@example.com"}):
            self.assertEqual(self.send(**override).status_code,422)
        self.assertEqual(self.client.post(self.path+"/no-action").status_code,200)
        self.assertEqual(self.send().status_code,409)

    def send(self,**overrides):
        return self.client.post(self.path+"/reply",json={"body":"Test response","confirmed":True,**overrides})

    def run_worker(self):
        asyncio.run(drain(self.box,self.sessions,lambda:self.now))

    def state(self):
        return self.client.get('/customer-support').json()['items'][0]['reply_state']

    def test_uncertain(self):
        self.send()
        self.box.reply.side_effect=TimeoutError
        self.run_worker()
        self.run_worker()
        self.assertEqual(self.state(),"uncertain")
        self.box.reply.assert_awaited_once()

    def test_previous_reply(self):
        self.send()
        self.box.request.side_effect=[[{"folderName":"Sent","folderId":"42"}],[{"receivedTime":self.now.timestamp()*1000,"threadId":"2"}]]
        self.run_worker()
        self.assertEqual(self.state(),"check_thread")
        self.box.reply.assert_not_called()

    def test_wrong_recipient(self):
        self.send()
        self.box.read.return_value=message(sender="other@example.com")
        self.run_worker()
        self.assertEqual(self.state(),"blocked")
        self.box.reply.assert_not_called()

    def test_gmail(self):
        with self.sessions() as db:
            db.get(SupportMessage,self.email.fingerprint).provider='gmail'
            db.commit()
        self.box.provider='gmail'
        self.box.request.side_effect=None
        self.box.request.return_value={"messages":[{"id":"1"}]}
        self.send()
        self.run_worker()
        self.assertEqual(self.state(),"sent")
        self.box.reply.assert_awaited_once()
