"""Synthetic worker and provider contract tests. No real mailbox/network calls."""
import asyncio
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
import base64
import os
import unittest
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.customer_support import SupportMessage, SupportState
from app.services import customer_support as worker
from app.services.customer_support_mail import Gmail, Zoho, Item
from app.services.customer_support_policy import Decision
from test_customer_support_policy import message, fulfilled, NOW

class FakeMailbox:
    provider="gmail"
    mailbox="support@example.org"
    read=AsyncMock()
    reply=AsyncMock()

class SupportWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine=create_engine("sqlite://", connect_args={"check_same_thread":False},poolclass=StaticPool)
        SupportMessage.__table__.create(self.engine)
        SupportState.__table__.create(self.engine)
        self.sessions=sessionmaker(bind=self.engine)
        self.db_patch=patch.object(worker,"SessionLocal",self.sessions);self.db_patch.start()
        self.mode_patch=patch.dict(os.environ,{"SUPPORT_MODE":"live"});self.mode_patch.start()
        self.clock_patch=patch.object(worker,"now",lambda:NOW);self.clock_patch.start()

    def tearDown(self):
        self.clock_patch.stop();self.mode_patch.stop();self.db_patch.stop();self.engine.dispose()

    def rows(self):
        with self.sessions() as db:
            return [(r.status,r.reason,r.order_number) for r in db.scalars(select(SupportMessage)).all()]

    async def test_cron_off_has_no_provider_calls(self):
        with patch.dict(os.environ,{"SUPPORT_MODE":"off"},clear=True),patch.object(worker,"poll",new=AsyncMock()) as poll,patch.object(worker,"send_digest",new=AsyncMock()) as digest:
            await worker.run_once()
            poll.assert_not_awaited()
            digest.assert_not_awaited()

    async def test_cron_runs_once_and_isolates_mailbox_failure(self):
        env={"SUPPORT_MODE":"test","DATABASE_URL":"sqlite://","SUPPORT_START_AT":"2026-12-20T00:00:00Z","SUPPORT_ZOHO_ADDRESS":"zoho@example.org","SUPPORT_GMAIL_ADDRESS":"gmail@example.org"}
        with patch.dict(os.environ,env),patch.object(worker,"Zoho",return_value="zoho"),patch.object(worker,"Gmail",return_value="gmail"),patch.object(worker,"poll",new=AsyncMock(side_effect=[RuntimeError(),None])) as poll,patch.object(worker,"send_digest",new=AsyncMock()) as digest,patch.object(worker,"verify_contact_queries",new=AsyncMock()):
            with self.assertRaises(RuntimeError):
                await worker.run_once()
            self.assertEqual(poll.await_count,2)
            digest.assert_not_awaited()
            self.assertEqual(worker.get_state("worker_mode"),"test")
            self.assertEqual(worker.get_state("worker_health"),"degraded")
            self.assertEqual(worker.get_state("health_gmail"),"ok")

    async def test_verified_lookup_shopify_only(self):
        service=AsyncMock()
        service.graphql.return_value={"orders":{"nodes":[fulfilled()],"pageInfo":{"hasNextPage":False}}}
        with patch.object(worker,"ShopifyService",return_value=service):
            result=await worker.shopify_decision(message())
        self.assertEqual(result.action,"send")
        query,variables=service.graphql.call_args.args
        self.assertIn("trackingInfo",query)
        self.assertIn('email:"buyer@example.com"',variables["query"])
        self.assertIn('name:"#333123"',variables["query"])

    async def test_courier_notification_is_visible_and_never_replied(self):
        mailbox=FakeMailbox();mailbox.read=AsyncMock(return_value=message(sender="sf360.support@shadowfax.in"));mailbox.reply=AsyncMock()
        with patch.object(worker,"ShopifyService") as shopify:
            await worker.process(mailbox,Item("1","2",NOW),set())
            shopify.assert_not_called()
        mailbox.reply.assert_not_awaited()
        with self.sessions() as db:
            row=db.scalar(select(SupportMessage))
            self.assertEqual((row.status,row.reason,row.sender),("no_action_required","courier_notification","sf360.support@shadowfax.in"))
            self.assertTrue(row.subject)

    async def test_auto_send_once_even_if_polled_twice(self):
        mailbox=FakeMailbox();mailbox.read=AsyncMock(return_value=message());mailbox.reply=AsyncMock()
        item=Item("1","2",NOW)
        with patch.object(worker,"shopify_decision",new=AsyncMock(return_value=Decision("send","verified_shopify_status","#333123","Verified tracking"))):
            await worker.process(mailbox,item,set());await worker.process(mailbox,item,set())
        mailbox.reply.assert_awaited_once()
        self.assertEqual(self.rows(),[("auto_replied","verified_shopify_status","#333123")])

    async def test_amendment_acknowledged_but_remains_open(self):
        mailbox=FakeMailbox();mailbox.read=AsyncMock(return_value=message(subject="Please change delivery address"));mailbox.reply=AsyncMock()
        item=Item("1","2",NOW)
        with patch.object(worker,"ShopifyService",return_value=AsyncMock(graphql=AsyncMock(return_value={"orders":{"nodes":[],"pageInfo":{"hasNextPage":False}}}))):
            await worker.process(mailbox,item,set());await worker.process(mailbox,item,set())
        mailbox.reply.assert_awaited_once()
        self.assertEqual(self.rows(),[("open","contact_amendment_requested","")])

    async def test_customer_exception_acknowledged_and_open(self):
        mailbox=FakeMailbox();mailbox.read=AsyncMock(return_value=message(body="Please refund my order"));mailbox.reply=AsyncMock()
        await worker.process(mailbox,Item("1","2",NOW),set())
        mailbox.reply.assert_awaited_once()
        self.assertEqual(self.rows(),[("open","complaint_or_action_requested","")])

    async def test_timeout_escalates_never_retries_send(self):
        mailbox=FakeMailbox();mailbox.read=AsyncMock(return_value=message());mailbox.reply=AsyncMock(side_effect=TimeoutError)
        item=Item("1","2",NOW)
        with patch.object(worker,"shopify_decision",new=AsyncMock(return_value=Decision("send","verified_shopify_status","#333123","Verified tracking"))):
            await worker.process(mailbox,item,set());await worker.process(mailbox,item,set())
        mailbox.reply.assert_awaited_once()
        self.assertEqual(self.rows()[0][:2],("open","send_outcome_uncertain"))

    async def test_missing_shopify_data_is_escalation(self):
        service=AsyncMock();service.graphql.side_effect=RuntimeError
        with patch.object(worker,"ShopifyService",return_value=service):
            result=await worker.shopify_decision(message())
        self.assertEqual(result.reason,"shopify_data_unavailable")

    async def test_test_mode_no_customer_email(self):
        mailbox=FakeMailbox();mailbox.read=AsyncMock(return_value=message());mailbox.reply=AsyncMock()
        with patch.dict(os.environ,{"SUPPORT_MODE":"test"}),patch.object(worker,"shopify_decision",new=AsyncMock(return_value=Decision("send","verified_shopify_status","#333123","Verified tracking"))):
            await worker.process(mailbox,Item("1","2",NOW),set())
        mailbox.reply.assert_not_awaited()
        self.assertEqual(self.rows()[0][0],"would_send")

    async def test_digest_once_after_9am_and_no_customer_email(self):
        gmail=AsyncMock()
        worker.claim("support@example.org",message(),Decision("escalate","missing_tracking_details","#333123"))
        with patch.dict(os.environ,{"SUPPORT_DIGEST_TO":"ops@example.org"}):
            await worker.send_digest(gmail);await worker.send_digest(gmail)
        gmail.send.assert_awaited_once()
        args=gmail.send.call_args.args
        self.assertEqual(args[0],"ops@example.org")
        self.assertIn("Unresolved escalations: 1",args[2])
        self.assertNotIn("buyer@example.com",args[2])

    async def test_message_delivery_targets_verified_sender_and_original_mailbox(self):
        gmail=Gmail("support@example.org")
        gmail.request=AsyncMock(return_value={"id":"confirmed"})
        await gmail.reply(message(),"Actual verified tracking")
        args=gmail.request.call_args
        payload=args.kwargs["payload"]
        raw=base64.urlsafe_b64decode(payload["raw"])
        parsed=BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(str(parsed["To"]),"buyer@example.com")
        self.assertEqual(str(parsed["From"]),"support@example.org")
        self.assertEqual(payload["threadId"],"2")
        self.assertEqual(str(parsed["Auto-Submitted"]),"auto-replied")
        with patch.dict(os.environ,{"SUPPORT_ZOHO_ACCOUNT_ID":"123","SUPPORT_ZOHO_INBOX_ID":"456"}):
            zoho=Zoho("support@example.org");zoho.request=AsyncMock()
            await zoho.reply(message(provider="zoho"),"Verified tracking")
        sent=zoho.request.call_args.kwargs["payload"]
        self.assertEqual(sent["fromAddress"],"support@example.org")
        self.assertEqual(sent["toAddress"],"buyer@example.com")
        self.assertEqual(sent["action"],"reply")

if __name__=="__main__":
    unittest.main()
