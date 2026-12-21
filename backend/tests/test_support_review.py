from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock
from dataclasses import replace
from datetime import timedelta
from app.services.support_review import START, OLDER, candidate, review
from test_customer_support_policy import message
from app.services.customer_support_mail import Item

class ReviewTests(IsolatedAsyncioTestCase):
    def test_examples(self):
        for subject,body,when in [
            ("Query for my order","I placed an order and did not receive tracking",START),
            ("Dilevery","Where is my order placed on 11th?",START),
            ("Re: A shipment from order 332883 is on the way","I didn't get my product",OLDER+timedelta(minutes=4))]:
            self.assertTrue(candidate(replace(message(subject,body),received_at=when)))
        self.assertFalse(candidate(replace(message(),received_at=OLDER)))
        self.assertFalse(candidate(message(automatic=True)))

    async def test_queue_only(self):
        from unittest.mock import patch
        box=Mock(provider="gmail",mailbox="test@example.org")
        box.has_human_reply=AsyncMock(return_value=True)
        box.read=AsyncMock(return_value=message())
        sessions=Mock()
        sessions.return_value.__enter__=Mock(return_value=Mock(scalars=Mock(return_value=[])))
        sessions.return_value.__exit__=Mock(return_value=False)
        claim=Mock()
        with patch("app.services.support_review.gmail_rows",new=AsyncMock(return_value=[Item("1","2",START)])):
            await review(box,sessions,claim,lambda k:"",Mock())
        self.assertEqual(claim.call_args.args[2].action,"escalate")
        self.assertEqual(claim.call_args.args[2].reason,"historical_reply_found_verify")
        box.reply.assert_not_called()
