"""Provider-specific mailbox clients using read + send OAuth access only."""
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import os
import time
from urllib.parse import quote

import httpx
from app.services.customer_support_policy import Incoming, parse_message

@dataclass(frozen=True)
class Item:
    remote_id: str
    thread_id: str
    received_at: datetime
    replied: bool = False

class MailError(RuntimeError):
    pass

class Mailbox:
    def __init__(self, provider, mailbox, token_url, base_url, prefix):
        self.provider = provider
        self.mailbox = mailbox
        self.token_url = token_url
        self.base_url = base_url
        self.prefix = prefix
        self._access = ""; self._expires = 0
        self.client_id = os.getenv(prefix + "_CLIENT_ID", "")
        self.secret = os.getenv(prefix + "_CLIENT_SECRET", "")
        self.refresh = os.getenv(prefix + "_REFRESH_TOKEN", "")

    async def request(self, method, path, *, params=None, payload=None):
        async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
            if not self._access or time.monotonic() > self._expires:
                response = await client.post(self.token_url, data={"grant_type": "refresh_token", "client_id": self.client_id,
                                              "client_secret": self.secret, "refresh_token": self.refresh})
                if response.status_code >= 400: raise MailError("token_refresh_failed")
                token = response.json()
                self._access = token.get("access_token", "")
                if not self._access: raise MailError("token_refresh_failed")
                self._expires = time.monotonic() + max(60, int(token.get("expires_in", 3600)) - 60)
            auth = ("Zoho-oauthtoken " if self.provider == "zoho" else "Bearer ") + self._access
            response = await client.request(method, self.base_url + path, params=params, json=payload,
                                            headers={"Authorization": auth, "Accept": "application/json"})
            if response.status_code == 401: self._access = ""
            if not 200 <= response.status_code < 300: raise MailError(f"{self.provider}_http_{response.status_code}")
            if response.status_code == 204 and method == "GET": return []
            result = response.json()
            if self.provider == "zoho":
                if int(result.get("status", {}).get("code", 0)) not in {200, 201}: raise MailError("zoho_api_error")
                return result.get("data")
            return result

    async def check_identity(self):
        raise NotImplementedError

    async def list_messages(self, cutoff):
        raise NotImplementedError

    async def read(self, item):
        raise NotImplementedError

    async def reply(self, email: Incoming, body: str):
        raise NotImplementedError

class Gmail(Mailbox):
    def __init__(self, mailbox):
        super().__init__("gmail", mailbox, "https://oauth2.googleapis.com/token", "https://gmail.googleapis.com/gmail/v1/users/me", "SUPPORT_GMAIL")

    async def check_identity(self):
        value = await self.request("GET", "/profile")
        if str(value.get("emailAddress", "")).casefold() != self.mailbox.casefold():
            raise MailError("incorrect_gmail_account")

    async def list_messages(self, cutoff):
        page = None; rows = []
        for _ in range(20):
            params = {"labelIds":"INBOX", "q":f"after:{int(cutoff.timestamp())}", "maxResults":100}
            if page: params["pageToken"] = page
            result = await self.request("GET", "/messages", params=params)
            for entry in result.get("messages", []):
                rows.append(Item(str(entry["id"]), str(entry["threadId"]), cutoff))
            page = result.get("nextPageToken")
            if not page: return rows
        raise MailError("gmail_poll_limit")

    async def read(self, item):
        result = await self.request("GET", "/messages/" + quote(item.remote_id, safe=""), params={"format":"raw"})
        raw = result["raw"]
        if len(raw) > 15_000_000: raise MailError("message_too_large")
        return parse_message("gmail", item.remote_id, str(result["threadId"]), base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), self.mailbox, datetime.fromtimestamp(int(result["internalDate"])/1000, tz=timezone.utc))

    async def has_human_reply(self, item):
        result = await self.request("GET", "/threads/" + quote(item.thread_id, safe=""), params={"format":"metadata"})
        messages = result.get("messages", [])
        target = next((m for m in messages if m.get("id") == item.remote_id), {})
        if not target: raise MailError("gmail_thread_missing")
        return any("SENT" in m.get("labelIds", []) and int(m.get("internalDate", 0)) >= int(target.get("internalDate", 0)) for m in messages)

    async def send(self, to, subject, body, email=None):
        msg = EmailMessage()
        msg["From"] = self.mailbox
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.mailbox.split("@")[-1])
        msg["Auto-Submitted"] = "auto-replied" if email else "auto-generated"
        if email and email.message_id:
            msg["In-Reply-To"] = email.message_id
            msg["References"] = (email.references + " " + email.message_id).strip()
        msg.set_content(body)
        payload = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}
        if email: payload["threadId"] = email.thread_id
        result = await self.request("POST", "/messages/send", payload=payload)
        if not result.get("id"): raise MailError("gmail_send_uncertain")

    async def reply(self, email, body):
        await self.send(email.sender, email.subject if email.subject.lower().startswith("re:") else "Re: " + email.subject, body, email)

class Zoho(Mailbox):
    def __init__(self, mailbox):
        region = os.getenv("SUPPORT_ZOHO_REGION", "in")
        if region not in {"in", "com", "eu", "com.au", "jp", "ae", "sa"}: raise MailError("unsupported_zoho_region")
        self.account_id = os.getenv("SUPPORT_ZOHO_ACCOUNT_ID", "")
        self.folder_id = os.getenv("SUPPORT_ZOHO_INBOX_ID", "")
        if not self.account_id.isdigit() or not self.folder_id.isdigit(): raise MailError("zoho_account_or_inbox_not_configured")
        super().__init__("zoho", mailbox, f"https://accounts.zoho.{region}/oauth/v2/token", f"https://mail.zoho.{region}/api", "SUPPORT_ZOHO")

    async def check_identity(self):
        data = await self.request("GET", "/accounts")
        matched = [row for row in data if str(row.get("accountId")) == self.account_id and
                   str(row.get("primaryEmailAddress", "")).casefold() == self.mailbox.casefold()]
        if not matched: raise MailError("incorrect_zoho_account")
        folders = await self.request("GET", f"/accounts/{self.account_id}/folders")
        if not any(str(row.get("folderId")) == self.folder_id and str(row.get("folderName", "")).lower() == "inbox" for row in folders):
            raise MailError("incorrect_zoho_inbox")

    async def list_messages(self, cutoff, responded=False):
        result = []
        for page in range(20):
            params = {"folderId":self.folder_id, "start":page*100+1, "limit":100, "status":"all",
                      "sortBy":"date", "sortorder":"false", "respondedMails":str(responded).lower()}
            data = await self.request("GET", f"/accounts/{self.account_id}/messages/view", params=params) or []
            for row in data:
                received = datetime.fromtimestamp(int(row["receivedTime"])/1000, tz=timezone.utc)
                if received < cutoff: return result
                result.append(Item(str(row["messageId"]), str(row.get("threadId") or row["messageId"]), received, responded))
            if len(data) < 100: return result
        raise MailError("zoho_poll_limit")

    async def read(self, item):
        result = await self.request("GET", f"/accounts/{self.account_id}/messages/{item.remote_id}/originalmessage")
        raw = result["content"]
        if len(raw) > 15_000_000: raise MailError("message_too_large")
        return parse_message("zoho", item.remote_id, item.thread_id, raw.encode(), self.mailbox, item.received_at)

    async def reply(self, email, body):
        await self.request("POST", f"/accounts/{self.account_id}/messages/{email.remote_id}",
                           payload={"fromAddress":self.mailbox, "toAddress":email.sender,
                                    "subject": email.subject if email.subject.lower().startswith("re:") else "Re: " + email.subject,
                                    "content":body, "mailFormat":"plaintext", "action":"reply"})

