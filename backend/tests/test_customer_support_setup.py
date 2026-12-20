"""Tests for off-mode setup: no actual provider calls or customer emails."""
import os
import unittest
from unittest.mock import AsyncMock, patch
import httpx

from app.services import customer_support_setup as setup

ENV = {"SUPPORT_MODE":"off", "SUPPORT_ZOHO_ADDRESS":"wecare@mumchies.com",
       "SUPPORT_ZOHO_CLIENT_ID":"fake-client", "SUPPORT_ZOHO_CLIENT_SECRET":"fake-secret-1234567890",
       "SUPPORT_ZOHO_REGION":"in", "SUPPORT_ZOHO_AUTH_CODE":"fake-code"}

class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_exchange_validates_identity_and_read_access(self):
        seen=[]
        def handle(request):
            seen.append(request)
            path=request.url.path
            if path.endswith("/token"):
                self.assertEqual(request.method,"POST")
                self.assertNotIn("fake-secret",str(request.url))
                return httpx.Response(200,json={"refresh_token":"fake-refresh","access_token":"fake-access"})
            self.assertEqual(request.headers["Authorization"],"Zoho-oauthtoken fake-access")
            if path.endswith("/accounts"):
                data=[{"accountId":"123","primaryEmailAddress":"wecare@mumchies.com"}]
            elif path.endswith("/folders"):
                data=[{"folderId":"456","folderName":"Inbox"}]
            else:
                data=[]
            return httpx.Response(200,json={"status":{"code":200},"data":data})
        client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch.dict(os.environ,ENV), patch.object(setup.httpx,"AsyncClient",return_value=client):
            self.assertEqual(await setup.exchange_and_discover("fake-code"),("fake-refresh","123","456"))
        self.assertEqual(len(seen),5)
        self.assertTrue(all(r.method=="GET" for r in seen[2:]))

    async def test_wrong_account_rejected(self):
        def handle(request):
            if request.url.path.endswith("/token"):
                return httpx.Response(200,json={"refresh_token":"fake-refresh","access_token":"fake-access"})
            return httpx.Response(200,json={"status":{"code":200},"data":[{"accountId":"123","primaryEmailAddress":"other@example.com"}]})
        client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch.dict(os.environ,ENV), patch.object(setup.httpx,"AsyncClient",return_value=client):
            with self.assertRaises(ValueError):
                await setup.exchange_and_discover("fake-code")

    async def test_code_claim_prevents_replay(self):
        with patch.dict(os.environ,ENV), patch.object(setup,"exchange_and_discover",new=AsyncMock()) as exchange:
            await setup.off_setup(lambda k:"",lambda k,v:None,lambda k:False,None,"")
            exchange.assert_not_awaited()

    async def test_setup_refuses_live_mode(self):
        with patch.dict(os.environ,dict(ENV,SUPPORT_MODE="live")):
            with self.assertRaises(RuntimeError):
                await setup.off_setup(None,None,None,None,"")

    def test_encryption_roundtrip(self):
        with patch.dict(os.environ,ENV):
            encrypted=setup.cipher().encrypt(b"fake-refresh")
            self.assertNotIn(b"fake-refresh",encrypted)
            self.assertEqual(setup.cipher().decrypt(encrypted),b"fake-refresh")
