import unittest
from unittest.mock import AsyncMock, patch

from test_customer_support_policy import message, fulfilled, NOW
from app.services import customer_support as worker
from app.services.customer_support_policy import precheck, customer_ack


class DeliveryQueries(unittest.IsolatedAsyncioTestCase):
    def test_shopping(self):
        for provider in ("gmail", "zoho"):
            for subject, body, expected in [
                ("Order", "How many days to deliver to pune", "5–7 working days"),
                ("How long does shipping take?", "", "PIN code"),
                ("How to place order", "", "https://mumchies.com/"),
                ("How can I place an order?", "", "Add to cart"),
            ]:
                result = precheck(message(subject, body, provider=provider))
                self.assertEqual(result.action, "send")
                self.assertIn(expected, result.reply)
                self.assertNotIn("order number", result.reply)

    def test_guards(self):
        for opts in (dict(auth=False), dict(automatic=True), dict(prior=True), dict(attachment=True)):
            self.assertNotEqual(precheck(message("How to place order", "", **opts)).action, "send")
        for body in ("I need a refund", "I already ordered", "Cancel my order"):
            self.assertNotEqual(precheck(message("How to place order", body)).action, "send")

    async def test_delivery_subject(self):
        for word, number in (("When", "332877"), ("Where", "332880")):
            email = message(f"{word} is the delivery of order {number}", "")
            row = dict(fulfilled(), name="#" + number)
            with patch.object(worker, "now", return_value=NOW), patch.object(worker, "ShopifyService") as service:
                request = service.return_value.graphql = AsyncMock()
                for rows in ([row], [], [dict(row, email="other@example.com")]):
                    request.return_value = {"orders": {"nodes": rows, "pageInfo": {"hasNextPage": False}}}
                    result = await worker.shopify_decision(email)
                    self.assertIn(number, request.call_args.args[1]["query"])
                    if rows == [row]:
                        self.assertIn("AWB1234", result.reply)
                    else:
                        self.assertEqual(result.reason, "order_email_unverified")
                        reply = customer_ack(result.reason).reply
                        self.assertIn("used at checkout", reply)
                        self.assertNotIn("AWB1234", reply)

    async def test_other_email_link_only(self):
        email = message("When is the delivery of order 332877", "")
        row = dict(fulfilled(), name="#332877", email="other@example.com")
        info = row["fulfillments"][0]["trackingInfo"][0]
        with patch.object(worker, "ShopifyService") as service:
            request = service.return_value.graphql = AsyncMock()
            request.return_value = {"orders": {"nodes": [row], "pageInfo": {"hasNextPage": False}}}
            for url in ("https://www.delhivery.com/track/package/AWB1234",
                        "https://www.delhivery.com/track-v2/package/AWB1234",
                        "https://tracker.shadowfax.in/#/awb/AWB1234/",
                        "https://mumchies-foods.shiprocket.co/tracking/AWB1234"):
                info["url"] = url
                result = await worker.shopify_decision(email)
                self.assertNotIn("email:", request.call_args.args[1]["query"])
                self.assertEqual(result.action, "send")
                self.assertEqual(result.reply, f"Hello,\n\nTrack your parcel here: {url}\n\nWarm regards,\nTeam Mumchies")
            for rows in ([row, row], [dict(row, name="#332878")], [dict(row, cancelledAt="yes")],
                         [dict(row, fulfillments=row["fulfillments"] * 2)]):
                self.assertIsNone(worker.tracking_link_only("332877", rows))
            for bad in (url + "?token=a", url.replace("AWB1234", "OTHER123"), "https://example.com/AWB1234"):
                info["url"] = bad
                self.assertIsNone(worker.tracking_link_only("332877", [row]))

    def test_subject_and_body_variants(self):
        for question in ("Delivery timeliness to delhi?", "Shipping timelines to Mumbai", "Delivery time lines to Delhi"):
            for args in ((question, ""), ("", question)):
                self.assertIn("5–7 working days", precheck(message(*args)).reply)
        for args in (("Status of order 333290", ""), ("Order 333290", "Status?"), ("", "Update on order #333290")):
            self.assertIsNone(precheck(message(*args)))
        self.assertEqual(precheck(message("Status of order 333290", "Please refund")).action, "escalate")

    def test_confirmed_preview(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app.api.routes.customer_support import public
        engine = create_engine("sqlite://")
        worker.SupportMessage.__table__.create(engine)
        sessions = sessionmaker(bind=engine)
        email = message("", "How to place a new order")
        decision = precheck(email)
        with patch.object(worker, "SessionLocal", sessions), patch.object(worker, "mode", return_value="live"):
            self.assertTrue(worker.claim("support@example.org", email, decision))
            with sessions() as db:
                self.assertIsNone(public(db.get(worker.SupportMessage, email.fingerprint))["auto_reply_body"])
            worker.complete(email.fingerprint, "auto_replied", auto_reply=decision.reply)
            with sessions() as db:
                record = public(db.get(worker.SupportMessage, email.fingerprint))
                self.assertEqual(record["auto_reply_body"], decision.reply)
                self.assertEqual(record["excerpt"], email.body)
                self.assertNotIn("template_preview", record)

    async def test_shadowfax_homepage_with_awb(self):
        row = dict(fulfilled(), name="333290")
        row["fulfillments"][0].update(displayStatus="FULFILLED", trackingInfo=[{
            "company":"Shadowfax", "url":"https://tracker.shadowfax.in/", "number":"SF12345678901"}])
        with patch.object(worker, "now", return_value=NOW), patch.object(worker, "ShopifyService") as service:
            request = service.return_value.graphql = AsyncMock()
            for address in (row["email"], "other@example.com"):
                request.return_value = {"orders":{"nodes":[dict(row, email=address)], "pageInfo":{"hasNextPage":False}}}
                result = await worker.shopify_decision(message("Status of order 333290", ""))
                self.assertIn("https://tracker.shadowfax.in/#/awb/SF12345678901/", result.reply)
                self.assertEqual(result.action, "send")
