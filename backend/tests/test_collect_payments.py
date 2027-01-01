"""Standalone payment safety tests: only mocked Razorpay calls."""
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
import unittest

from fastapi import HTTPException
from app.api.routes import collect_payments as c


class CollectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        p = patch.object(c, "settings", SimpleNamespace(data_dir=Path(temp.name), auth_enabled=False))
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(c, "razorpay_configured", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.request = SimpleNamespace(state=SimpleNamespace())
        self.input = c.CollectionInput(request_id=uuid4(), name="Test Customer", phone="9876543210", amount="450.50", comments="Test conversion")

    def link(self, **kwargs):
        data = dict(id="plink_Test1", short_url="https://rzp.io/i/test", reference_id="COL-"+self.input.request_id.hex, currency="INR", amount=45050, amount_paid=0, status="created")
        data.update(kwargs)
        return data

    def test_create_and_prevent_duplicates(self):
        with patch.object(c, "gateway", AsyncMock(return_value=self.link())) as g:
            row = asyncio.run(c.create(self.input,self.request))
            self.assertEqual(row["state"],"pending")
            self.assertEqual(asyncio.run(c.create(self.input,self.request)),row)
            with self.assertRaises(HTTPException) as e:
                asyncio.run(c.create(self.input.model_copy(update={"request_id":uuid4()}),self.request))
            self.assertEqual(e.exception.status_code,409)
            self.assertEqual(g.await_count,1)
            data = g.call_args.kwargs["json"]
            self.assertEqual(data["customer"],{"name":"Test Customer","contact":"+919876543210"})
            self.assertEqual(data["description"],"Test conversion")
            self.assertEqual(data["notify"],{"sms":False,"email":False})
            self.assertFalse(data["reminder_enable"])
            self.assertFalse(data["accept_partial"])
            self.assertEqual(data["amount"],45050)
            self.assertEqual(asyncio.run(c.history(self.request,0,50))[0]["reference"],row["reference"])

    def test_paid_needs_captured_exact_amount_and_reference(self):
        paid = self.link(status="paid",amount_paid=45050,payments=[{"payment_id":"pay_Test1","status":"captured","amount":45050,"created_at":1798790400}])
        with patch.object(c,"gateway",AsyncMock(side_effect=[self.link(),self.link(),self.link(amount=1),self.link(status="paid",amount_paid=45050,payments=[]),paid])) as g:
            row=asyncio.run(c.create(self.input,self.request))
            self.assertEqual(asyncio.run(c.verify(row["reference"],self.request))["state"],"pending")
            with self.assertRaises(HTTPException):
                asyncio.run(c.verify(row["reference"],self.request))
            self.assertEqual(asyncio.run(c.verify(row["reference"],self.request))["state"],"review")
            result=asyncio.run(c.verify(row["reference"],self.request))
            self.assertEqual(result["state"],"paid")
            self.assertEqual(result["payment_id"],"pay_Test1")
            self.assertTrue(result["payment_at"])
            self.assertTrue(result["checked_at"])
            self.assertEqual(g.call_args.args,("GET","payment_links/plink_Test1"))

    def test_ambiguous_creation_recovers_without_another_post(self):
        with patch.object(c,"gateway",AsyncMock(side_effect=[HTTPException(502,"unknown"),{"payment_links":[self.link()]}])) as g:
            with self.assertRaises(HTTPException):
                asyncio.run(c.create(self.input,self.request))
            row=asyncio.run(c.create(self.input,self.request))
            self.assertEqual(row["state"],"creating")
            result=asyncio.run(c.verify(row["reference"],self.request))
            self.assertEqual(result["state"],"pending")
            self.assertEqual(g.await_count,2)
            self.assertEqual(g.call_args.args,("GET","payment_links"))

    def test_auth_and_read_only_connection(self):
        with patch.object(c,"gateway",AsyncMock(return_value={"payment_links":[{"private":"discard"}]})) as g:
            self.assertEqual(asyncio.run(c.config(self.request)),{"connected":True})
            self.assertEqual(g.call_args.args,("GET","payment_links"))
            with patch.object(c.settings,"auth_enabled",True):
                with self.assertRaises(HTTPException) as e:
                    asyncio.run(c.create(self.input,self.request))
                self.assertEqual(e.exception.status_code,403)
            self.assertEqual(g.await_count,1)

    def test_expiry_and_amount_validation(self):
        with patch.object(c,"gateway",AsyncMock(side_effect=[self.link(),self.link(status="expired")])):
            row=asyncio.run(c.create(self.input,self.request))
            self.assertEqual(asyncio.run(c.verify(row["reference"],self.request))["state"],"expired")
        with self.assertRaises(ValueError):
            c.CollectionInput(**{**self.input.model_dump(),"amount":"0"})
