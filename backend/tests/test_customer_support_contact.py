"""Contact hints and pending-order resolution; no actual Shopify/mail calls."""
from copy import deepcopy
from datetime import timedelta
import unittest
from unittest.mock import AsyncMock, patch

from app.services import customer_support as worker
from app.services.customer_support_policy import contact_hints
from test_customer_support_policy import message, fulfilled, NOW

def reply(rows, more=False):
    return {"orders":{"nodes":rows,"pageInfo":{"hasNextPage":more}}}

def order(number, delivered=False, days=2):
    row=deepcopy(fulfilled())
    row["name"]="#"+str(number)
    row["createdAt"]=(NOW-timedelta(days=days)).isoformat()
    if delivered: row["fulfillments"][0]["displayStatus"]="DELIVERED"
    return row

class ContactLookupTests(unittest.IsolatedAsyncioTestCase):
    async def run_lookup(self, mail, responses):
        service=AsyncMock()
        service.graphql.side_effect=responses
        with patch.object(worker,"ShopifyService",return_value=service),patch.object(worker,"now",return_value=NOW):
            result=await worker.shopify_decision(mail)
        return result, service

    async def test_single_pending_excludes_delivered_and_old_and_cancelled(self):
        cancelled=order(333125);cancelled["cancelledAt"]=NOW.isoformat()
        rows=[order(333123,True),order(333124),cancelled,order(333126,days=40)]
        decision,_=await self.run_lookup(message(subject="Where is my order?"),[reply(rows)])
        self.assertEqual((decision.action,decision.order_number),("send","#333124"))
        self.assertIn("Track your order:",decision.reply)

    async def test_multiple_pending_asks_order_number_without_disclosure(self):
        decision,_=await self.run_lookup(message(subject="Where is my order?"),[reply([order(333123),order(333124)])])
        self.assertEqual((decision.action,decision.reason),("send","clarify_order_number"))
        self.assertNotIn("333123",decision.reply)
        self.assertNotIn("333124",decision.reply)
        self.assertNotIn("AWB1234",decision.reply)

    async def test_no_pending_asks_details(self):
        decision,_=await self.run_lookup(message(subject="Where is my order?"),[reply([order(333123,True),order(333124,True)])])
        self.assertEqual(decision.reason,"clarify_order_details")

    async def test_phone_and_name_disambiguate_sender_orders(self):
        a,b=order(333123),order(333124)
        a["shippingAddress"]={"name":"Sample Buyer","phone":"+91 98765 43210"}
        b["shippingAddress"]={"name":"Other Buyer","phone":"+91 87654 32109"}
        mail=message(subject="Where is my order?",body="Phone: 98765-43210\nName: Sample Buyer")
        self.assertEqual(contact_hints(mail),(["+919876543210"],["sample buyer"]))
        decision, service=await self.run_lookup(mail,[reply([a,b])])
        self.assertEqual(decision.order_number,"#333123")
        self.assertIn("shippingAddress",service.graphql.call_args.args[0])

    async def test_phone_candidate_different_email_never_discloses(self):
        customer={"id":"gid://shopify/Customer/123","firstName":"Sample","lastName":"Buyer",
                  "defaultPhoneNumber":{"phoneNumber":"+919876543210"}}
        row=order(333123);row["email"]="other@example.com";row["customer"]={"id":customer["id"]}
        mail=message(subject="Where is my order?",body="Phone: 9876543210")
        decision,service=await self.run_lookup(mail,[reply([]),{"customers":{"nodes":[customer],"pageInfo":{"hasNextPage":False}}},reply([row])])
        self.assertEqual((decision.action,decision.reason,decision.reply),("escalate","contact_match_requires_email_verification",""))
        self.assertIn("phone:",service.graphql.call_args_list[1].args[1]["query"])
        self.assertIn("customer_id:123",service.graphql.call_args_list[2].args[1]["query"])

    async def test_incomplete_60_day_search_requeries_last_30(self):
        decision,service=await self.run_lookup(message(subject="Where is my order?"),[reply([order(333122)],True),reply([order(333123)])])
        self.assertEqual(decision.order_number,"#333123")
        self.assertIn((NOW-timedelta(days=30)).date().isoformat(),service.graphql.call_args.args[1]["query"])

    async def test_explicit_order_number_has_priority(self):
        decision,_=await self.run_lookup(message(),[reply([order(333123,True),order(333124)])])
        self.assertEqual(decision.order_number,"#333123")

    async def test_clarification_number_follow_up(self):
        mail=message(subject="Re: Where is my order?",body="333123",prior=True)
        with patch.object(worker,"is_clarification_reply",return_value=True):
            clarified=worker.clarification_input(mail)
        decision,_=await self.run_lookup(clarified,[reply([order(333123)])])
        self.assertEqual(decision.order_number,"#333123")
        with patch.object(worker,"is_clarification_reply",return_value=False):
            unchanged=worker.clarification_input(mail)
        decision,_=await self.run_lookup(unchanged,[])
        self.assertEqual(decision.reason,"customer_follow_up")

    def test_order_number_not_phone(self):
        self.assertEqual(contact_hints(message(subject="Where is order #9876543210?")),([],[]))

    async def test_no_matching_order_asks_number_or_phone(self):
        decision,_=await self.run_lookup(message(subject="Where is my order?"),[reply([])])
        self.assertEqual((decision.action,decision.reason),("send","clarify_order_details"))
        self.assertIn("and/or the mobile number",decision.reply)

    async def test_contact_amendment_acknowledged_and_escalated(self):
        for subject in ("Please update my shipping address","Correct mobile number","Delivery address is wrong"):
            decision,service=await self.run_lookup(message(subject=subject),[])
            self.assertEqual((decision.action,decision.reason),("send_escalate","contact_amendment_requested"))
            self.assertIn("changes are not confirmed",decision.reply)
            service.graphql.assert_not_awaited()

    async def test_phone_only_clarification_follow_up(self):
        mail=message(subject="Re: Where is my order?",body="9876543210",prior=True)
        with patch.object(worker,"is_clarification_reply",return_value=True):
            clarified=worker.clarification_input(mail)
        self.assertEqual(contact_hints(clarified),(["+919876543210"],[]))
        row=order(333123);row["phone"]="+919876543210"
        decision,_=await self.run_lookup(clarified,[reply([row])])
        self.assertEqual(decision.order_number,"#333123")
