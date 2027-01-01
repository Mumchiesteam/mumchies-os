"""No live network, charges, or shipments."""
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import unittest
from fastapi import HTTPException
from app.api.routes import manual_orders as m


def payload(payment="cod"):
    return m.CreateInput(name="Example Customer", email="test@example.com", phone="9876543210",
                         address1="123 Example Road", city="Bengaluru", state="Karnataka", pincode="560076",
                         items=[{"variant_id":"gid://shopify/ProductVariant/123", "quantity":2}],
                         shipping="30", payment=payment, request_id=uuid4(), expected_total="530")


def totals(value="530"):
    return {"totalPriceSet":{"shopMoney":{"amount":value,"currencyCode":"INR"}},
            "totalTaxSet":{"shopMoney":{"amount":"25","currencyCode":"INR"}}}


class ManualOrdersTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(m, "settings", SimpleNamespace(data_dir=Path(self.temp.name), auth_enabled=False))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.context = SimpleNamespace(state=SimpleNamespace())

    def test_product_search_prefixes_without_quoted_wildcard(self):
        with patch.object(m, "shopify", AsyncMock(return_value={"products":{"nodes":[]}})) as shopify:
            assert asyncio.run(m.products(self.context, "Dry Fruit")) == []
            assert shopify.call_args.args[1]["q"] == "status:active AND title:Dry* AND title:Fruit*"
            assert asyncio.run(m.products(self.context, "!!!")) == []
            assert shopify.await_count == 1

    def test_cod_single_completion(self):
        p=payload()
        with patch.object(m, "quote", AsyncMock(return_value=totals())), patch.object(m,"shopify",AsyncMock(side_effect=[
            {"draftOrderCreate":{"draftOrder":{"id":"draft-1",**totals()}}},
            {"draftOrderComplete":{"draftOrder":{"order":{"id":"order-1","name":"#1","displayFinancialStatus":"PENDING"}}}}
        ])) as shopify:
            r=asyncio.run(m.create(p,self.context))
            assert r["state"]=="created"
            assert asyncio.run(m.create(p,self.context))==r
            assert shopify.await_count==2
            assert shopify.call_args.args[1]["pending"] is True
            draft=shopify.call_args_list[0].args[1]["input"]
            assert draft["shippingAddress"]==draft["billingAddress"]
            assert "OS_MANUAL_COD" in draft["tags"]


    def test_prepaid_unpaid_is_draft_only(self):
        p=payload("prepaid")
        with patch.object(m,"razorpay_configured",return_value=True), patch.object(m,"quote",AsyncMock(return_value=totals())), patch.object(m,"shopify",AsyncMock(side_effect=[
            {"draftOrderCreate":{"draftOrder":{"id":"draft-1",**totals()}}},
            {"draftOrder":{"id":"draft-1","status":"OPEN",**totals()}},
            {"draftOrderComplete":{"draftOrder":{"order":{"id":"order-1","name":"#1","displayFinancialStatus":"PAID"}}}}
        ])) as shopify, patch.object(m,"gateway",AsyncMock(side_effect=[
            {"id":"plink_1","short_url":"https://rzp.io/example"},
            {"status":"created"},
            {"status":"paid","id":"plink_1","reference_id":"OS-"+p.request_id.hex,"currency":"INR","amount":53000,"amount_paid":53000}
        ])):
            r=asyncio.run(m.create(p,self.context))
            assert r["state"]=="awaiting_payment" and r["order_id"] is None
            assert shopify.await_count==1
            assert asyncio.run(m.verify(r["reference"],self.context))["state"]=="awaiting_payment"
            assert shopify.await_count==1
            assert asyncio.run(m.verify(r["reference"],self.context))["state"]=="created"
            assert shopify.call_args.args[1]["pending"] is False


    def test_unconfigured_gateway_creates_nothing(self):
        p=payload("prepaid")
        with patch.object(m,"razorpay_configured",return_value=False), patch.object(m,"shopify",AsyncMock()) as shopify:
            with self.assertRaises(HTTPException) as e:
                asyncio.run(m.create(p,self.context))
            assert e.exception.status_code==503
            shopify.assert_not_awaited()
            assert not m.get("OS-"+p.request_id.hex)


    def test_unknown_write_outcome_never_retries(self):
        p=payload()
        with patch.object(m,"quote",AsyncMock(return_value=totals())), patch.object(m,"shopify",AsyncMock(side_effect=HTTPException(502,"unknown"))) as shopify:
            with self.assertRaises(HTTPException):
                asyncio.run(m.create(p,self.context))
            assert asyncio.run(m.create(p,self.context))["state"]=="creating"
            assert shopify.await_count==1

    def test_mismatched_amount_does_not_complete(self):
        p=payload("prepaid")
        with patch.object(m,"razorpay_configured",return_value=True), patch.object(m,"quote",AsyncMock(return_value=totals())), patch.object(m,"shopify",AsyncMock(return_value={"draftOrderCreate":{"draftOrder":{"id":"draft-1",**totals()}}})) as shopify, patch.object(m,"gateway",AsyncMock(side_effect=[
            {"id":"plink_1","short_url":"https://rzp.io/example"},
            {"status":"paid","id":"plink_1","reference_id":"OS-"+p.request_id.hex,"currency":"INR","amount":53000,"amount_paid":100}
        ])):
            result=asyncio.run(m.create(p,self.context))
            with self.assertRaises(HTTPException) as e:
                asyncio.run(m.verify(result["reference"],self.context))
            assert e.exception.status_code==409
            assert shopify.await_count==1

    def test_changed_quote_does_not_create(self):
        p=payload()
        with patch.object(m,"quote",AsyncMock(return_value=totals("531"))), patch.object(m,"shopify",AsyncMock()) as shopify:
            with self.assertRaises(HTTPException) as e:
                asyncio.run(m.create(p,self.context))
            assert e.exception.status_code==409
            shopify.assert_not_awaited()
