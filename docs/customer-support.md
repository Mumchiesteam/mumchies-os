# Mumchies OS — Customer Support

This optional module provides a touchless routine order-status response, an OS escalation queue, and a once-daily summary. It is disabled by default. Shopify Admin GraphQL is the **only** order/tracking lookup; no courier API or internal shipment/order database is used for customer answers. The internal database stores only support processing state, escalations, and audit metadata.

## Onboarding (secure administrator steps)

Use **Render secret environment variables on the independent cron service**, never GitHub, chat, or checked-in .env files. Authorize separate OAuth clients for the exact two business mailbox identities. The ChatGPT Gmail connector is not a production OAuth credential for this service.

- Zoho Mail: register a Zoho API client in the mailbox's data center. Grant `ZohoMail.accounts.READ,ZohoMail.folders.READ,ZohoMail.messages.READ,ZohoMail.messages.CREATE`. Obtain an offline refresh token securely using Zoho's OAuth flow, and identify the account and Inbox IDs from the authorized account/folders endpoints. Verify the authenticated account and inbox match; the implementation fails closed on mismatch.
- Gmail: enable Gmail API in an authorized Google Cloud project. Create an OAuth client, authorize the business Gmail account using `https://www.googleapis.com/auth/gmail.readonly` and `https://www.googleapis.com/auth/gmail.send`, and configure a durable offline refresh token. A Google OAuth app in testing can have short-lived refresh tokens; resolve applicable consent/app verification requirements before unattended production use.
- Shopify: confirm the existing Admin token can read orders, protected order email, and fulfillment tracking fields. No write scope is required by customer support.

### Render settings

| Name | Usage |
|--|--|
| SUPPORT_MODE | `off` (default), `test` (no outgoing email), `live` |
| SUPPORT_START_AT | Explicit timezone-aware ISO timestamp; pre-activation mail is excluded |
| SUPPORT_ZOHO_ADDRESS | Actual Zoho business mailbox address |
| SUPPORT_ZOHO_REGION | Actual data center suffix (e.g. in or com) |
| SUPPORT_ZOHO_ACCOUNT_ID | Verified account ID |
| SUPPORT_ZOHO_INBOX_ID | Verified Inbox folder ID |
| SUPPORT_ZOHO_CLIENT_ID | OAuth client ID |
| SUPPORT_ZOHO_CLIENT_SECRET | Secret |
| SUPPORT_ZOHO_REFRESH_TOKEN | Secret |
| SUPPORT_GMAIL_ADDRESS | Actual Gmail business mailbox address |
| SUPPORT_GMAIL_CLIENT_ID | OAuth client ID |
| SUPPORT_GMAIL_CLIENT_SECRET | Secret |
| SUPPORT_GMAIL_REFRESH_TOKEN | Secret |
| SUPPORT_DIGEST_TO | Authorized internal email recipient |
| SUPPORT_OS_URL | Current OS website URL |

Production enablement: deploy with mode off first; verify schema migration and authenticated Customer Support page. Set credentials and a forward-looking start time; use test mode and controlled customer support examples from test order email addresses, verify identity, Shopify query, tracking, escalation queue and mailbox health. **Do not enable live until these end-to-end smoke tests pass.** When starting live, set a new activation timestamp so test/historical mail will not be processed again. No recurring approval of routine replies is needed in live mode. The independent Render cron (`*/5 * * * *`, Singapore, command `python -m app.services.customer_support`, root `backend`) processes both mailboxes and checks the digest once per invocation, at or after 09:00 IST. It exits after each invocation, and its queue and worker status are persisted in Postgres. It requires the same `DATABASE_URL` and Shopify credentials as OS, configured securely on the cron, not on the web service. The API never polls or sends. A stale heartbeat is shown after 15 minutes. Render, database and provider availability are still dependencies.

## Safety & limitations

- Only reply to the authenticated From address with an exact Shopify order-email match. DMARC verification and directly addressed mail are required. No guessed customer identity or alternate Reply-To. If no explicit order number, match recent orders using the rules below. Partial/multiple fulfillments, old unfulfilled/overdue shipments, unverified sender, attachments, complaints and follow-ups go to the queue. Unknown/new statuses are escalated.
- Only the Shopify-provided secure tracking URL and carrier data are shared. A label or tracking number alone is not dispatch evidence. No unsupported ETA or delivery promise. Shopify may not receive all carrier scans: no direct courier fallback is used.
- Initial classification is deliberately conservative and English-oriented; measure coverage on sample emails before expanding. Mismatched/unrecognized data is escalated rather than answered using guesses. Gmail mail unrelated to customer support and automatic/bulk messages are ignored.
- A cross-inbox RFC Message-ID fingerprint and persistent send claim prevent repeat sends. A provider timeout/ambiguous response or interrupted send is escalated, not blindly retried. Staff should check the original mailbox Sent folder before following up on uncertain sends.
- Queue visible to authenticated owner/admin only; staff review the displayed email excerpt and resolve by recording notes after responding in the original mailbox. No automatic refund, cancellation, address edit, phone edit, or order mutation is executed. Verified initial phone/address amendment requests receive an acknowledgment and remain open in the escalation queue; changes are not promised. The digest contains counts, reasons, source mailbox and verified order references, but no customer email or email body.
- Initial operational thresholds (3 days unfulfilled / 14 days undelivered) are conservative defaults, not delivery SLAs. Confirm against real operational timing.
- The cron is billed by active compute time with a monthly minimum; no extra LLM is introduced. Gmail OAuth and Zoho API availability must be verified with the account's own plan and settings.

## Testing

`cd backend && python -m pytest tests/test_customer_support_policy.py tests/test_customer_support_worker.py tests/test_customer_support_route.py`

The tests are synthetic, including idempotency, identity verification, Shopify-only query, provider reply payloads, exception routing, and digest timing. Verify real provider authorization and response payloads before deployment to live.

### Additional order identification

Phone numbers written in common Indian mobile formats and explicitly stated full customer names or names in normal signatures can narrow Shopify orders. Where necessary, the worker searches Shopify customer records using phone/name and checks the resulting customer's orders. On a routine inquiry with no explicit order number and multiple matching orders, only non-cancelled, not-confirmed-delivered orders created in the preceding 30 days qualify for the pending-order rule. One pending order is handled by the existing verified status policy; multiple pending orders receive a generic request for the order number. A direct, authenticated reply to that clarification containing exactly one order number or phone/contact hints may be checked again automatically. No match or no pending order triggers a generic request for the order number and/or mobile number used at checkout; an unsuccessful clarification follow-up goes to the queue rather than repeating requests. Phone and name are lookup hints only: a different order email requires human verification and no tracking details are sent. Failed or incomplete Shopify searches fail closed.

Identifiers are extracted from the new subject and body, including unlabeled Indian mobile numbers, explicit and bare six-digit order references in status inquiries, and common English/Hinglish/Hindi routine phrases. Incidental PIN codes, AWBs, OTPs, and amounts are not used as order identifiers when labeled. This is deterministic text processing, not a language model. Exact sender verification remains mandatory for order disclosure.

Customer-response policy: recognized genuine customer inquiries receive verified status, a clarification, or a generic acknowledgment while the case remains open in OS. Clear business/sales/marketing mail and automated messages are ignored on both inboxes. Vague emails are checked against recent Shopify buyer identity; unknown senders without a customer inquiry are ignored. Pure courtesy replies are ignored. Phone/address amendment requests are acknowledged and, when possible, linked to the verified Shopify order in the queue; no Shopify or courier mutation is performed. Customer-data disclosure still requires an authenticated direct sender and verified order email. Unverified messages and uncertain send outcomes are not blindly replied to.
