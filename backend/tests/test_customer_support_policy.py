from copy import deepcopy
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
import unittest
from app.services.customer_support_policy import parse_message, decide, pick_order, precheck, safe_url

NOW = datetime(2026, 12, 20, 8, tzinfo=timezone.utc)
SENDER = "buyer@example.com"
MAILBOX = "support@example.org"

def message(subject="Where is my order #333123?", body="Please share the tracking link.", sender=SENDER,
            auth=True, reply_to=None, prior=False, attachment=False, automatic=False, provider="gmail"):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = MAILBOX
    m["Subject"] = subject
    m["Message-ID"] = "<id@example.com>"
    if auth: m["Authentication-Results"] = ("mx.google.com" if provider=="gmail" else "mx.zoho.in") + "; dmarc=pass header.from=example.com"
    if reply_to: m["Reply-To"] = reply_to
    if prior: m["In-Reply-To"] = "<previous@example.org>"
    if automatic: m["Auto-Submitted"] = "auto-replied"
    m.set_content(body)
    if attachment: m.add_attachment(b"test", maintype="application", subtype="octet-stream", filename="proof.png")
    return parse_message(provider, "1", "2", m.as_bytes(), MAILBOX, NOW)

def fulfilled():
    return {"name":"#333123","email":SENDER,"displayFulfillmentStatus":"FULFILLED","cancelledAt":None,
            "createdAt":(NOW-timedelta(days=2)).isoformat(),
            "fulfillments":[{"status":"SUCCESS","displayStatus":"IN_TRANSIT","estimatedDeliveryAt":(NOW+timedelta(days=2)).isoformat(),
                 "trackingInfo":[{"company":"Delhivery","number":"AWB1234","url":"https://example.com/track/AWB1234"}]}]}

class SupportPolicyTests(unittest.TestCase):
    def test_verified_tracking_from_shopify(self):
        result=decide(message(), fulfilled(), NOW)
        self.assertEqual(result.action,"send")
        self.assertIn("in transit",result.reply)
        self.assertIn("AWB1234",result.reply)
        self.assertIn("22 Dec 2026",result.reply)

    def test_zoho_verification(self):
        self.assertEqual(decide(message(provider="zoho"), fulfilled(), NOW).action,"send")

    def test_no_awb_means_escalate(self):
        order=fulfilled(); order["fulfillments"][0]["trackingInfo"]=[]
        self.assertEqual(decide(message(),order,NOW).action,"escalate")

    def test_label_is_not_dispatch(self):
        order=fulfilled(); order["fulfillments"][0]["displayStatus"]="LABEL_PRINTED"
        result=decide(message(),order,NOW)
        self.assertEqual(result.action,"send")
        self.assertIn("do not yet show a confirmed", result.reply)

    def test_duplicate_mailbox_fingerprint(self):
        self.assertEqual(message().fingerprint,message(provider="zoho").fingerprint)

    def test_authentication_and_exact_owner_required(self):
        for email in [message(auth=False), message(reply_to="other@example.com")]:
            self.assertEqual(decide(email,fulfilled(),NOW).action,"escalate")
        wrong=fulfilled();wrong["email"]="other@example.com"
        self.assertEqual(decide(message(),wrong,NOW).action,"escalate")

    def test_no_order_ambiguous_order_and_no_disclosure(self):
        order=fulfilled(); second=deepcopy(order);second["name"]="#333124"
        self.assertIsNone(pick_order(message(subject="Where is my order?"),[order,second],False))
        self.assertIsNone(pick_order(message(),[order],True))
        result=decide(message(),None,NOW)
        self.assertEqual(result.action,"escalate");self.assertEqual(result.reply,"")

    def test_explicit_order_number_match(self):
        order=fulfilled(); second=deepcopy(order);second["name"]="#333124"
        self.assertEqual(pick_order(message(),[order,second],False),order)
        self.assertIsNone(pick_order(message(subject="Where is my order #333123 or #333124?"),[order,second],False))

    def test_not_received_after_delivered(self):
        order=fulfilled();order["fulfillments"][0]["displayStatus"]="DELIVERED"
        result=decide(message(body="I have not received my order"),order,NOW)
        self.assertEqual(result.reason,"delivered_not_received")

    def test_cancellation_refund_attachment_and_followup(self):
        for email in [message(body="Please refund my order"),message(body="Cancel it and send tracking"),message(attachment=True),message(prior=True)]:
            self.assertNotEqual(decide(email,fulfilled(),NOW).action,"send")

    def test_no_bot_loops(self):
        self.assertEqual(precheck(message(automatic=True)).action,"ignore")
        self.assertEqual(precheck(message(sender="no-reply@example.com")).action,"ignore")

    def test_gmail_non_support_is_ignored(self):
        self.assertEqual(precheck(message(subject="Monthly meeting",body="Please confirm your attendance.")).action,"ignore")

    def test_new_unfulfilled_and_aged_unfulfilled(self):
        order=fulfilled();order["displayFulfillmentStatus"]="UNFULFILLED";order["fulfillments"]=[]
        self.assertEqual(decide(message(),order,NOW).action,"send")
        order["createdAt"]=(NOW-timedelta(days=4)).isoformat()
        self.assertEqual(decide(message(),order,NOW).reason,"unfulfilled_aged_order")

    def test_past_eta_and_multiple_fulfillments(self):
        order=fulfilled();order["fulfillments"][0]["estimatedDeliveryAt"]=(NOW-timedelta(days=1)).isoformat()
        self.assertEqual(decide(message(),order,NOW).reason,"past_estimated_delivery")
        order=fulfilled();order["fulfillments"].append(deepcopy(order["fulfillments"][0]))
        self.assertEqual(decide(message(),order,NOW).action,"escalate")

    def test_no_estimated_delivery_is_invented(self):
        order=fulfilled();order["fulfillments"][0]["estimatedDeliveryAt"]=None
        self.assertNotIn("Estimated delivery:",decide(message(),order,NOW).reply)
        self.assertFalse(safe_url("http://example.com"))
        self.assertFalse(safe_url("https://buyer:password@example.com"))

if __name__ == "__main__":
    unittest.main()

class NoticeTests(unittest.TestCase):
    def test_exact_courier_senders_regardless_of_subject(self):
        for sender in ("lops_ndr@shiprocket.com", "website.queries@shadowfax.in", "sf360.support@shadowfax.in"):
            for provider in ("gmail", "zoho"):
                result = precheck(message(sender=sender.upper(), subject="Urgent refund #333123", provider=provider, attachment=True))
                self.assertEqual((result.action, result.reason), ("ignore", "courier_notification"))
        self.assertNotEqual(getattr(precheck(message(sender="other@shadowfax.in")), "reason", None), "courier_notification")

    def test_sender_and_template_must_match(self):
        for sender, subject in [
            ("info@net.shiprocket.in","Your COD Remittance has been initiated"),
            ("info@net.shiprocket.in","#123- Labels as requested by you few moments ago"),
            ("foscos-notifications@fssai.gov.in","Urgent: Submission of Annual Return for FY 2021-2022 pending !!"),
            ("customer_support@cx.delhivery.com","WBN: 1234 - Reattempt or Delay in delivery / consignee pickup / return - update"),
            ("support@workindia.in", """Mumchies Foods, "I'm Test, ready to join as Sales Executive" """),
        ]:
            self.assertEqual(precheck(message(sender=sender,subject=subject)).action,"ignore")
            self.assertNotEqual(getattr(precheck(message(subject=subject)),"action",None),"ignore")
