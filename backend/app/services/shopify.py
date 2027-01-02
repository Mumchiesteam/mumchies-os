"""Shopify Admin API access used by Mumchies OS."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

from app.core.config import settings
from app.schemas.orders import ExternalTracking, OrderProduct, ShippingAddress, ShopifyOrder
from app.services.repeat_customers import mark_repeat_customers

LOGGER = logging.getLogger(__name__)

# Safe, confident tracking-URL templates for a small set of known providers - reuses the exact
# pattern already used elsewhere in this codebase (see DelhiveryService/normalize_tracking).
# Deliberately NOT populated for providers we aren't sure of the public tracking URL for; those
# just show the tracking number without a link rather than risk an invented/incorrect URL.
_KNOWN_TRACKING_URL_TEMPLATES = {
    "delhivery": "https://www.delhivery.com/track-v2/package/{awb}",
}


def _shopify_datetime(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class ShopifyConfigurationError(RuntimeError):
    """Raised when Shopify credentials have not been configured."""


class ShopifySyncError(RuntimeError):
    """Safe error raised when a Shopify address write cannot be completed."""

    def __init__(self, message: str, *, user_errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.user_errors = user_errors or []


class ShopifyService:
    """Small reusable, GET-only wrapper around the Shopify Admin API."""

    _token_cache: dict[str, Any] | None = None
    _token_lock = asyncio.Lock()
    _orders_cache: dict[tuple[str, str], tuple[float, list[ShopifyOrder]]] = {}
    _reporting_orders_cache: dict[tuple[str, str, str, str], tuple[float, list[ShopifyOrder]]] = {}
    # Operational reads and historical reporting have deliberately separate
    # coordination. A long Analytics query must never queue an Orders request.
    _orders_lock = asyncio.Lock()
    _reporting_orders_lock = asyncio.Lock()
    _repeat_refresh_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
    _orders_cache_ttl_seconds = 300
    _single_order_cache: dict[tuple[str, str, str], tuple[float, ShopifyOrder]] = {}
    _single_order_cache_ttl_seconds = 120
    _reporting_cache_max_entries = 2
    _single_order_cache_max_entries = 128

    @classmethod
    def _prune_caches(cls) -> None:
        now = time.monotonic()
        cls._reporting_orders_cache = {key: value for key, value in cls._reporting_orders_cache.items() if value[0] > now}
        if len(cls._reporting_orders_cache) > cls._reporting_cache_max_entries:
            oldest = sorted(cls._reporting_orders_cache, key=lambda key: cls._reporting_orders_cache[key][0])
            for key in oldest[:-cls._reporting_cache_max_entries]:
                cls._reporting_orders_cache.pop(key, None)
        cls._single_order_cache = {key: value for key, value in cls._single_order_cache.items() if value[0] > now}
        if len(cls._single_order_cache) > cls._single_order_cache_max_entries:
            oldest = sorted(cls._single_order_cache, key=lambda key: cls._single_order_cache[key][0])
            for key in oldest[:-cls._single_order_cache_max_entries]:
                cls._single_order_cache.pop(key, None)
        LOGGER.info(
            "shopify_cache_sizes operational_entries=%d reporting_entries=%d single_order_entries=%d repeat_tasks=%d",
            len(cls._orders_cache), len(cls._reporting_orders_cache), len(cls._single_order_cache),
            sum(1 for task in cls._repeat_refresh_tasks.values() if not task.done()),
        )

    def __init__(
        self,
        store: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        api_version: str | None = None,
    ) -> None:
        self.store = (store or settings.shopify_store or settings.shopify_store_url or "").removeprefix("https://").removesuffix("/")
        self.client_id = client_id or settings.shopify_client_id
        self.client_secret = client_secret or settings.shopify_client_secret
        self.api_version = api_version or settings.shopify_api_version
        self.static_access_token = settings.shopify_token if store is None else None

    def _validate_configuration(self) -> None:
        oauth_configured = bool(self.client_id and self.client_secret)
        if not (self.store and self.api_version and (self.static_access_token or oauth_configured)):
            raise ShopifyConfigurationError(
                "SHOPIFY_STORE_URL and SHOPIFY_TOKEN, or SHOPIFY_STORE, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET, and SHOPIFY_API_VERSION must be configured."
            )

    async def _get_access_token(self) -> str:
        self._validate_configuration()
        if self.static_access_token:
            return self.static_access_token

        cached = self._token_cache
        now = time.time()
        if cached and cached["expires_at"] > now:
            return cached["access_token"]

        async with self._token_lock:
            cached = self._token_cache
            now = time.time()
            if cached and cached["expires_at"] > now:
                return cached["access_token"]

            url = f"https://{self.store}/admin/oauth/access_token"
            data = {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.post(url, data=data)
                response.raise_for_status()

            payload = response.json()
            access_token = payload.get("access_token")
            if not access_token:
                raise ShopifyConfigurationError("Shopify did not return an access token.")

            expires_in = int(payload.get("expires_in") or 0)
            cache_ttl = max(expires_in - 60, 60)
            self._token_cache = {
                "access_token": access_token,
                "expires_at": time.time() + cache_ttl,
            }
            return access_token

    async def _admin_headers(self) -> dict[str, str]:
        return {
            "X-Shopify-Access-Token": await self._get_access_token(),
            "Content-Type": "application/json",
        }

    async def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a current-version Admin GraphQL operation with safe errors."""
        url = f"https://{self.store}/admin/api/{self.api_version}/graphql.json"
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                url,
                json={"query": query, "variables": variables or {}},
                headers=await self._admin_headers(),
            )
        if response.status_code >= 400:
            raise ShopifySyncError(f"Shopify Admin GraphQL request failed ({response.status_code}).")
        body = response.json()
        errors = body.get("errors") or []
        if errors:
            message = str((errors[0] or {}).get("message") or "Shopify rejected the GraphQL operation.")
            raise ShopifySyncError(message, user_errors=errors)
        return body.get("data") or {}

    async def granted_access_scopes(self) -> set[str]:
        data = await self.graphql(
            "query CurrentAppScopes { currentAppInstallation { accessScopes { handle } } }"
        )
        scopes = ((data.get("currentAppInstallation") or {}).get("accessScopes") or [])
        return {str(scope.get("handle")) for scope in scopes if scope.get("handle")}

    async def get_order_fulfillment_context(self, order_gid: str) -> dict[str, Any]:
        """Return open fulfillment orders plus existing fulfillment tracking."""
        query = """query OrderFulfillmentContext($id: ID!) {
          order(id: $id) {
            id name cancelledAt displayFulfillmentStatus
            fulfillmentOrders(first: 100) {
              nodes {
                id status
                assignedLocation { location { id name } }
                supportedActions { action }
                lineItems(first: 100) { nodes { id remainingQuantity totalQuantity } }
              }
            }
            fulfillments(first: 100) {
              id status trackingInfo(first: 10) { company number url }
              fulfillmentOrders(first: 100) { nodes { id } }
            }
          }
        }"""
        data = await self.graphql(query, {"id": order_gid})
        order = data.get("order")
        if not isinstance(order, dict):
            raise ShopifySyncError("The Shopify order could not be found.")
        return order

    async def create_fulfillment(self, fulfillment_input: dict[str, Any]) -> dict[str, Any]:
        mutation = """mutation FulfillmentCreate($fulfillment: FulfillmentInput!) {
          fulfillmentCreate(fulfillment: $fulfillment) {
            fulfillment { id status trackingInfo(first: 10) { company number url } }
            userErrors { field message }
          }
        }"""
        data = await self.graphql(mutation, {"fulfillment": fulfillment_input})
        payload = data.get("fulfillmentCreate") or {}
        errors = payload.get("userErrors") or []
        if errors:
            raise ShopifySyncError(
                str(errors[0].get("message") or "Shopify rejected fulfillment creation."),
                user_errors=errors,
            )
        fulfillment = payload.get("fulfillment")
        if not isinstance(fulfillment, dict) or not fulfillment.get("id"):
            raise ShopifySyncError("Shopify did not return a fulfillment identifier.")
        return fulfillment

    async def update_fulfillment_tracking(
        self,
        fulfillment_id: str,
        tracking_input: dict[str, Any],
        *,
        notify_customer: bool,
    ) -> dict[str, Any]:
        mutation = """mutation FulfillmentTrackingUpdate(
          $id: ID!, $tracking: FulfillmentTrackingInput!, $notify: Boolean!
        ) {
          fulfillmentTrackingInfoUpdate(
            fulfillmentId: $id, trackingInfoInput: $tracking, notifyCustomer: $notify
          ) {
            fulfillment { id status trackingInfo(first: 10) { company number url } }
            userErrors { field message }
          }
        }"""
        data = await self.graphql(mutation, {
            "id": fulfillment_id,
            "tracking": tracking_input,
            "notify": notify_customer,
        })
        payload = data.get("fulfillmentTrackingInfoUpdate") or {}
        errors = payload.get("userErrors") or []
        if errors:
            raise ShopifySyncError(
                str(errors[0].get("message") or "Shopify rejected the tracking update."),
                user_errors=errors,
            )
        return payload.get("fulfillment") or {"id": fulfillment_id}

    async def get_order_address_context(self, order_id: str) -> dict[str, Any]:
        url = f"https://{self.store}/admin/api/{self.api_version}/orders/{order_id}.json"
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(url, params={"fields": "id,customer,shipping_address"}, headers=await self._admin_headers())
        if response.status_code >= 400:
            raise ShopifySyncError(f"Shopify order lookup failed ({response.status_code}).")
        order = response.json().get("order") or {}
        customer = order.get("customer") or {}
        return {
            "order_id": str(order.get("id") or order_id),
            "customer_id": str(customer.get("id")) if customer.get("id") is not None else None,
            "shipping_address": order.get("shipping_address") or {},
        }

    async def get_order_cancellation_context(self, order_id: str) -> dict[str, Any]:
        query = """query CancellationContext($id: ID!) { order(id: $id) { id name cancelledAt displayFulfillmentStatus } }"""
        data = await self.graphql(query, {"id": f"gid://shopify/Order/{order_id}"})
        order = data.get("order")
        if not isinstance(order, dict):
            return {"exists": False, "cancelled": False, "fulfillment_status": None}
        return {
            "exists": True,
            "cancelled": bool(order.get("cancelledAt")),
            "fulfillment_status": order.get("displayFulfillmentStatus"),
            "order_number": str(order.get("name") or "").lstrip("#") or None,
        }

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        mutation = """mutation CancelOrder($orderId: ID!, $refundMethod: OrderCancelRefundMethodInput!) {
          orderCancel(orderId: $orderId, reason: CUSTOMER, refundMethod: $refundMethod, restock: false, notifyCustomer: false) {
            job { id done }
            orderCancelUserErrors { field message }
          }
        }"""
        data = await self.graphql(mutation, {"orderId": f"gid://shopify/Order/{order_id}", "refundMethod": {"originalPaymentMethodsRefund": False}})
        payload = data.get("orderCancel") or {}
        errors = payload.get("orderCancelUserErrors") or []
        if errors:
            raise ShopifySyncError(str(errors[0].get("message") or "Shopify rejected order cancellation."), user_errors=errors)
        job = payload.get("job") or {}
        return {"status": "cancelled" if job.get("done") else "cancellation_requested", "job_id": job.get("id")}

    @staticmethod
    def _shopify_address(address: dict[str, Any]) -> dict[str, Any]:
        name = str(address.get("customer_name") or address.get("name") or "").strip()
        names = name.split(maxsplit=1)
        return {
            "first_name": names[0] if names else "",
            "last_name": names[1] if len(names) > 1 else "",
            "address1": address.get("address_line1") or address.get("address") or "",
            "address2": " ".join(filter(None, [address.get("address_line2"), address.get("landmark")])),
            "city": address.get("city") or "",
            "province": address.get("state") or "",
            "country": address.get("country") or "India",
            "zip": address.get("pincode") or address.get("zip") or "",
            "phone": address.get("phone") or "",
        }

    @staticmethod
    def _normalized_address(address: dict[str, Any]) -> tuple[str, ...]:
        def text(value: Any) -> str:
            return " ".join(str(value or "").casefold().split())

        def phone(value: Any) -> str:
            digits = "".join(character for character in str(value or "") if character.isdigit())
            return digits[-10:]

        return (
            text(address.get("address1") or address.get("address_line1") or address.get("address")),
            text(address.get("address2") or address.get("address_line2")),
            text(address.get("city")),
            text(address.get("province") or address.get("state")),
            text(address.get("zip") or address.get("pincode")),
            phone(address.get("phone")),
        )

    @classmethod
    def match_customer_address(cls, original: dict[str, Any], saved: list[dict[str, Any]]) -> dict[str, Any] | None:
        identifiers = {
            str(value) for value in (
                original.get("id"), original.get("address_id"), original.get("customer_address_id")
            ) if value is not None
        }
        if identifiers:
            for address in saved:
                if str(address.get("id")) in identifiers:
                    return address
        target = cls._normalized_address(original)
        if not any(target):
            return None
        return next((address for address in saved if cls._normalized_address(address) == target), None)

    async def update_order_shipping_address(self, order_id: str, corrected: dict[str, Any]) -> None:
        shipping = self._shopify_address(corrected)
        shipping["firstName"] = shipping.pop("first_name")
        shipping["lastName"] = shipping.pop("last_name")
        if str(shipping["country"]).strip().casefold() in {"india", "in"}:
            shipping.pop("country")
            shipping["countryCode"] = "IN"
        query = """mutation OrderAddressUpdate($input: OrderInput!) {
          orderUpdate(input: $input) { order { id } userErrors { field message } }
        }"""
        payload = {
            "query": query,
            "variables": {
                "input": {
                    "id": f"gid://shopify/Order/{order_id}",
                    "shippingAddress": shipping,
                }
            },
        }
        url = f"https://{self.store}/admin/api/{self.api_version}/graphql.json"
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(url, json=payload, headers=await self._admin_headers())
        if response.status_code >= 400:
            raise ShopifySyncError(f"Shopify order address update failed ({response.status_code}).")
        body = response.json()
        errors = body.get("errors") or ((body.get("data") or {}).get("orderUpdate") or {}).get("userErrors") or []
        if errors:
            message = errors[0].get("message") if isinstance(errors[0], dict) else str(errors[0])
            raise ShopifySyncError(f"Shopify rejected the order address update: {message}")

    async def get_customer_addresses(self, customer_id: str) -> list[dict[str, Any]]:
        url = f"https://{self.store}/admin/api/{self.api_version}/customers/{customer_id}/addresses.json"
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(url, params={"limit": "250"}, headers=await self._admin_headers())
        if response.status_code >= 400:
            raise ShopifySyncError(f"Shopify customer address lookup failed ({response.status_code}).")
        return [value for value in response.json().get("addresses", []) if isinstance(value, dict)]

    async def update_customer_address(
        self, customer_id: str, original: dict[str, Any], corrected: dict[str, Any], *, set_as_default: bool = False
    ) -> dict[str, Any]:
        addresses = await self.get_customer_addresses(customer_id)
        matched = self.match_customer_address(original, addresses)
        desired = self._shopify_address(corrected)
        # Reuse a previously saved corrected address before editing or creating another.
        # Normalize address/phone formatting, while retaining the recipient identity.
        def same_address(candidate: dict[str, Any]) -> bool:
            def text(value: Any) -> str:
                return " ".join(str(value or "").casefold().split())

            return (
                self._normalized_address(candidate) == self._normalized_address(desired)
                and all(text(candidate.get(key)) == text(desired.get(key)) for key in ("first_name", "last_name"))
                and (
                    text(candidate.get("country")) == text(desired.get("country"))
                    or (text(candidate.get("country_code")) == "in" and text(desired.get("country")) in {"india", "in"})
                )
            )

        exact = next((a for a in addresses if a.get("id") is not None and same_address(a)), None)
        created = False
        if exact is not None:
            result = exact
        else:
            body = {"address": desired}
            async with httpx.AsyncClient(timeout=20.0) as client:
                if matched and matched.get("id") is not None:
                    address_id = str(matched["id"])
                    url = f"https://{self.store}/admin/api/{self.api_version}/customers/{customer_id}/addresses/{address_id}.json"
                    response = await client.put(url, json=body, headers=await self._admin_headers())
                else:
                    url = f"https://{self.store}/admin/api/{self.api_version}/customers/{customer_id}/addresses.json"
                    response = await client.post(url, json=body, headers=await self._admin_headers())
                    created = True
            if response.status_code >= 400:
                raise ShopifySyncError(f"Shopify customer address update failed ({response.status_code}).")
            result = response.json().get("customer_address") or response.json().get("address") or {}
        address_id = result.get("id") or (matched or {}).get("id")
        if address_id is None:
            raise ShopifySyncError("Shopify did not confirm the saved customer address ID.")
        is_default = bool(result.get("default"))
        if set_as_default and not is_default:
            default_url = f"https://{self.store}/admin/api/{self.api_version}/customers/{customer_id}/addresses/{address_id}/default.json"
            async with httpx.AsyncClient(timeout=20.0) as client:
                default_response = await client.put(default_url, json={}, headers=await self._admin_headers())
            if default_response.status_code >= 400:
                raise ShopifySyncError(f"Shopify saved the customer address but could not make it default ({default_response.status_code}).")
            default_result = default_response.json().get("customer_address") or default_response.json().get("address") or {}
            is_default = str(default_result.get("id")) == str(address_id) and default_result.get("default") is True
            if not is_default:
                # A successful response without positive default evidence needs readback.
                current = await self.get_customer_addresses(customer_id)
                is_default = any(str(a.get("id")) == str(address_id) and a.get("default") is True for a in current)
            if not is_default:
                raise ShopifySyncError("Shopify saved the customer address but did not confirm it as the default.")
        return {"created": created, "address_id": str(address_id), "preserved_default": is_default}

    async def get_latest_orders(self, limit: int | None = None, *, force_refresh: bool = False) -> list[ShopifyOrder]:
        """Fetch and normalize recent Shopify orders with cursor pagination. This method never writes to Shopify."""
        cache_key = (self.store, self.api_version or "")
        if limit is None and not force_refresh:
            cached = self._orders_cache.get(cache_key)
            if cached and cached[0] > time.monotonic():
                LOGGER.info("shopify_operational cache=hit orders=%d", len(cached[1]))
                return list(cached[1])

        lock_started = time.perf_counter()
        async with self._orders_lock:
            lock_wait_ms = (time.perf_counter() - lock_started) * 1000
            if limit is None and not force_refresh:
                cached = self._orders_cache.get(cache_key)
                if cached and cached[0] > time.monotonic():
                    return list(cached[1])

            fetch_started = time.perf_counter()
            orders = await self._fetch_orders(limit)
            LOGGER.info(
                "shopify_operational cache=miss lock_wait_ms=%.2f fetch_ms=%.2f orders=%d",
                lock_wait_ms, (time.perf_counter() - fetch_started) * 1000, len(orders),
            )
            if limit is None:
                self._orders_cache[cache_key] = (
                    time.monotonic() + self._orders_cache_ttl_seconds,
                    list(orders),
                )
                self._start_repeat_enrichment(cache_key, orders)
            return orders

    async def _fetch_orders(self, limit: int | None = None) -> list[ShopifyOrder]:
        # Full customer history is intentionally not on the operational path.
        # Unresolved repeat status remains None until the background enrichment
        # updates the cached order objects.
        return await self._fetch_orders_for_enrichment(limit, include_transactions=True)

    def _start_repeat_enrichment(self, cache_key: tuple[str, str], orders: list[ShopifyOrder]) -> None:
        task = self._repeat_refresh_tasks.get(cache_key)
        if task and not task.done():
            return

        async def enrich() -> None:
            started = time.perf_counter()
            try:
                await self._enrich_repeat_customer_history(orders)
            finally:
                LOGGER.info("shopify_repeat_enrichment duration_ms=%.2f orders=%d", (time.perf_counter() - started) * 1000, len(orders))
                self._repeat_refresh_tasks.pop(cache_key, None)

        self._repeat_refresh_tasks[cache_key] = asyncio.create_task(enrich())

    async def get_order(self, order_id: str) -> ShopifyOrder:
        """Fetch one current Shopify order without loading the 15-day queue."""
        access_token = await self._get_access_token()
        fields = "id,name,status,order_number,created_at,customer,email,phone,shipping_address,line_items,shipping_lines,total_price,current_total_price,total_outstanding,financial_status,fulfillment_status,cancelled_at,tags,payment_gateway_names,fulfillments"
        url = f"https://{self.store}/admin/api/{self.api_version}/orders/{order_id}.json"
        headers = {"X-Shopify-Access-Token": access_token}
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(url, params={"fields": fields}, headers=headers)
            response.raise_for_status()
            raw = response.json().get("order")
            if not isinstance(raw, dict):
                raise ShopifySyncError("Shopify returned an invalid order response.")
            if str(raw.get("financial_status") or "").casefold() == "partially_paid":
                raw["_transaction_summary"] = await self._transaction_summary(client, str(raw["id"]), headers)
        order = self._to_order(raw)
        self._prune_caches()
        self._single_order_cache[(self.store, self.api_version or "", order_id)] = (
            time.monotonic() + self._single_order_cache_ttl_seconds, order,
        )
        self._prune_caches()
        return order

    def get_cached_order(self, order_id: str) -> ShopifyOrder | None:
        """Return a recent display snapshot; never use this at a mutation boundary."""
        self._prune_caches()
        cached = self._single_order_cache.get((self.store, self.api_version or "", order_id))
        if not cached or cached[0] <= time.monotonic():
            return None
        return cached[1]

    @staticmethod
    def _repeat_email(value: object) -> str:
        return str(value or "").strip().casefold()

    @staticmethod
    def _repeat_phone(value: object) -> str:
        digits = re.sub(r"\D", "", str(value or ""))
        return digits[-10:] if len(digits) >= 10 else digits

    @staticmethod
    def _search_value(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    async def _repeat_history_rows(self, orders: list[ShopifyOrder]) -> list[dict[str, Any]]:
        """Read matching Shopify history in bounded batches without blocking the Orders response."""
        identities: list[str] = []
        for order in orders:
            if order.customer_id:
                identities.append(f"customer_id:{order.customer_id}")
            elif self._repeat_email(order.email):
                identities.append(f'email:"{self._search_value(self._repeat_email(order.email))}"')
            elif self._repeat_phone(order.phone):
                identities.append(f'phone:"{self._search_value(self._repeat_phone(order.phone))}"')
        identities = list(dict.fromkeys(identities))
        if not identities:
            return []
        query = """query RepeatCustomerHistory($query: String!, $after: String) {
          orders(first: 250, after: $after, query: $query, sortKey: CREATED_AT, reverse: true) {
            nodes {
              id createdAt cancelledAt test tags email phone
              customer { id email phone }
            }
            pageInfo { hasNextPage endCursor }
          }
        }"""
        customer_targets = {str(order.customer_id): f"customer_id:{order.customer_id}" for order in orders if order.customer_id}
        email_targets = {self._repeat_email(order.email): f'email:"{self._search_value(self._repeat_email(order.email))}"' for order in orders if not order.customer_id and self._repeat_email(order.email)}
        phone_targets = {self._repeat_phone(order.phone): f'phone:"{self._search_value(self._repeat_phone(order.phone))}"' for order in orders if not order.customer_id and self._repeat_phone(order.phone)}

        async def fetch_chunk(chunk: list[str]) -> list[dict[str, Any]]:
            oldest_by_identity: dict[str, dict[str, Any]] = {}
            after: str | None = None
            while True:
                data = await self.graphql(query, {"query": " OR ".join(chunk), "after": after})
                connection = data.get("orders") or {}
                for value in connection.get("nodes") or []:
                    if not isinstance(value, dict):
                        continue
                    # Filter before reducing to the oldest row per identity. An
                    # older cancelled/test order must not hide a genuine purchase.
                    tags = {str(tag).strip().casefold() for tag in value.get("tags") or []}
                    if value.get("cancelledAt") or value.get("test") or tags.intersection({"test", "test order"}):
                        continue
                    customer = value.get("customer") or {}
                    customer_id = str(customer.get("id") or "").rsplit("/", 1)[-1]
                    identity = customer_targets.get(customer_id)
                    if identity is None:
                        identity = email_targets.get(self._repeat_email(value.get("email") or customer.get("email")))
                    if identity is None:
                        identity = phone_targets.get(self._repeat_phone(value.get("phone") or customer.get("phone")))
                    if identity in chunk:
                        oldest_by_identity[identity] = value
                page_info = connection.get("pageInfo") or {}
                if not page_info.get("hasNextPage"):
                    return list(oldest_by_identity.values())
                after = str(page_info.get("endCursor") or "") or None
                if after is None:
                    raise ShopifyConfigurationError("Shopify repeat-history pagination omitted its cursor.")

        chunks = [identities[start:start + 250] for start in range(0, len(identities), 250)]
        pages = await asyncio.gather(*(fetch_chunk(chunk) for chunk in chunks))
        return [row for page in pages for row in page]

    async def _enrich_repeat_customer_history(self, orders: list[ShopifyOrder]) -> None:
        if not orders:
            return
        try:
            history = await self._repeat_history_rows(orders)
        except ShopifySyncError:
            return
        canonical: list[dict[str, Any]] = []
        for previous in history:
            customer = previous.get("customer") or {}
            customer_gid = str(customer.get("id") or "")
            canonical.append({
                "id": str(previous.get("id") or "").rsplit("/", 1)[-1],
                "created_at": previous.get("createdAt") or "1970-01-01T00:00:00+00:00",
                "cancelled_at": previous.get("cancelledAt"), "test": previous.get("test"),
                "tags": ",".join(previous.get("tags") or []),
                "email": previous.get("email") or customer.get("email"),
                "phone": previous.get("phone") or customer.get("phone"),
                "customer": {"id": customer_gid.rsplit("/", 1)[-1]} if customer_gid else None,
                "shipping_address": {},
            })
        enriched = mark_repeat_customers(orders, canonical)
        for order, value in zip(orders, enriched, strict=True):
            order.is_repeat_customer = value.is_repeat_customer
            order.customer_orders_count = 2 if value.is_repeat_customer else 1

    async def get_orders_for_ndr_enrichment(self) -> list[ShopifyOrder]:
        """Read recent orders without per-order transaction calls; NDR needs identity and fulfilment data only."""
        return await self._fetch_orders_for_enrichment(None, include_transactions=False)

    async def get_active_unfulfilled_orders(self) -> list[ShopifyOrder]:
        """Read every accessible unfulfilled order for reconciliation, without the Orders lookback."""
        access_token = await self._get_access_token()
        fields = "id,name,status,order_number,created_at,customer,email,phone,shipping_address,line_items,shipping_lines,total_price,current_total_price,total_outstanding,financial_status,fulfillment_status,cancelled_at,tags,payment_gateway_names,fulfillments"
        url = f"https://{self.store}/admin/api/{self.api_version}/orders.json"
        headers = {"X-Shopify-Access-Token": access_token}
        orders: list[ShopifyOrder] = []
        next_url: str | None = url
        params: dict[str, str] | None = {
            "status": "any",
            "fulfillment_status": "unfulfilled",
            "limit": "250",
            "order": "created_at desc",
            "fields": fields,
        }
        seen_urls: set[str] = set()
        async with httpx.AsyncClient(timeout=20.0) as client:
            while next_url:
                if next_url in seen_urls:
                    raise ShopifyConfigurationError("Shopify pagination repeated a page URL.")
                seen_urls.add(next_url)
                response = await client.get(next_url, params=params, headers=headers)
                response.raise_for_status()
                payload = response.json().get("orders", [])
                orders.extend(self._to_order(order) for order in payload)
                next_url = self._next_page_url(response.headers.get("link"))
                params = None
        return orders

    async def get_orders_created_between(self, start: datetime, end: datetime) -> list[ShopifyOrder]:
        """Read a bounded business-reporting period without changing the operational lookback."""
        self._prune_caches()
        cache_key = (self.store, self.api_version or "", start.isoformat(), end.isoformat())
        cached = self._reporting_orders_cache.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return list(cached[1])

        async with self._reporting_orders_lock:
            cached = self._reporting_orders_cache.get(cache_key)
            if cached and cached[0] > time.monotonic():
                return list(cached[1])
            orders = await self._fetch_orders_created_between(start, end)
            self._reporting_orders_cache[cache_key] = (
                time.monotonic() + self._orders_cache_ttl_seconds,
                list(orders),
            )
            self._prune_caches()
            return orders

    async def iter_orders_created_between(self, start: datetime, end: datetime):
        """Yield normalized Shopify pages without retaining a full reporting period."""
        access_token = await self._get_access_token()
        fields = "id,name,status,order_number,created_at,customer,email,phone,shipping_address,line_items,shipping_lines,total_price,current_total_price,total_outstanding,financial_status,fulfillment_status,cancelled_at,tags,payment_gateway_names,fulfillments"
        next_url: str | None = f"https://{self.store}/admin/api/{self.api_version}/orders.json"
        params: dict[str, str] | None = {
            "status": "any", "limit": "250", "order": "created_at desc", "fields": fields,
            "created_at_min": start.isoformat(), "created_at_max": end.isoformat(),
        }
        seen_urls: set[str] = set()
        async with httpx.AsyncClient(timeout=20.0) as client:
            while next_url:
                if next_url in seen_urls:
                    raise ShopifyConfigurationError("Shopify pagination repeated a page URL.")
                seen_urls.add(next_url)
                response = await client.get(next_url, params=params, headers={"X-Shopify-Access-Token": access_token})
                response.raise_for_status()
                raw_page = response.json().get("orders", [])
                yield [self._to_order(value) for value in raw_page if isinstance(value, dict)]
                next_url = self._next_page_url(response.headers.get("link"))
                params = None

    async def _fetch_orders_created_between(self, start: datetime, end: datetime) -> list[ShopifyOrder]:
        access_token = await self._get_access_token()
        fields = "id,name,status,order_number,created_at,customer,email,phone,shipping_address,line_items,shipping_lines,total_price,current_total_price,total_outstanding,financial_status,fulfillment_status,cancelled_at,tags,payment_gateway_names,fulfillments"
        url = f"https://{self.store}/admin/api/{self.api_version}/orders.json"
        headers = {"X-Shopify-Access-Token": access_token}
        raw_orders: list[dict[str, Any]] = []
        next_url: str | None = url
        params: dict[str, str] | None = {
            "status": "any", "limit": "250", "order": "created_at desc", "fields": fields,
            "created_at_min": start.isoformat(), "created_at_max": end.isoformat(),
        }
        seen_urls: set[str] = set()
        async with httpx.AsyncClient(timeout=20.0) as client:
            while next_url:
                if next_url in seen_urls:
                    raise ShopifyConfigurationError("Shopify pagination repeated a page URL.")
                seen_urls.add(next_url)
                response = await client.get(next_url, params=params, headers=headers)
                response.raise_for_status()
                payload = response.json().get("orders", [])
                raw_orders.extend(value for value in payload if isinstance(value, dict))
                next_url = self._next_page_url(response.headers.get("link"))
                params = None
        orders = [self._to_order(value) for value in raw_orders]
        await self._enrich_repeat_customer_history(orders)
        return orders

    async def _fetch_orders_for_enrichment(self, limit: int | None = None, *, include_transactions: bool) -> list[ShopifyOrder]:
        access_token = await self._get_access_token()
        fields = "id,name,status,order_number,created_at,customer,email,phone,shipping_address,line_items,shipping_lines,total_price,current_total_price,total_outstanding,financial_status,fulfillment_status,cancelled_at,tags,payment_gateway_names,fulfillments"
        url = f"https://{self.store}/admin/api/{self.api_version}/orders.json"
        headers = {"X-Shopify-Access-Token": access_token}
        orders: list[ShopifyOrder] = []
        next_url: str | None = url
        created_at_min = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
        params: dict[str, str] | None = {
            "status": "any",
            "limit": "250",
            "order": "created_at desc",
            "created_at_min": created_at_min,
            "fields": fields,
        }
        seen_urls: set[str] = set()
        async with httpx.AsyncClient(timeout=20.0) as client:
            while next_url:
                if next_url in seen_urls:
                    raise ShopifyConfigurationError("Shopify pagination repeated a page URL.")
                seen_urls.add(next_url)
                response = await self._queue_get(client, next_url, params=params, headers=headers, scope="orders")
                payload = response.json().get("orders", [])
                # The order's authoritative outstanding amount already determines the
                # paid and COD amounts. Fetch transactions only when that amount is
                # absent; detailed order reads still retrieve transaction history.
                # Avoid a burst of one transaction request per partial-COD order.
                if include_transactions:
                    for order in payload:
                        if (str(order.get("financial_status") or "").casefold() == "partially_paid"
                                and order.get("total_outstanding") in (None, "")):
                            order["_transaction_summary"] = await self._transaction_summary(client, str(order["id"]), headers)
                orders.extend(self._to_order(order) for order in payload)
                if limit is not None and len(orders) >= limit:
                    return orders[:limit]
                next_url = self._next_page_url(response.headers.get("link"))
                if payload and min(_shopify_datetime(order["created_at"]) for order in payload) < _shopify_datetime(created_at_min):
                    next_url = None
                params = None

        return orders

    @staticmethod
    async def _queue_get(client: httpx.AsyncClient, url: str, *, headers: dict[str, str], scope: str,
                         params: dict[str, str] | None = None) -> httpx.Response:
        """Retry only safe reads; log upstream status without URLs or credentials."""
        for attempt in range(3):
            response = await client.get(url, params=params, headers=headers)
            try:
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                LOGGER.warning("Shopify read failed scope=%s status=%d attempt=%d", scope, status, attempt + 1)
                if status not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise
                try:
                    retry_after = float(error.response.headers.get("Retry-After", "0"))
                except (TypeError, ValueError):
                    retry_after = 0
                await asyncio.sleep(min(10.0, max(1.0 * (2 ** attempt), retry_after)))
        raise AssertionError("unreachable")

    async def _transaction_summary(self, client: httpx.AsyncClient, order_id: str, headers: dict[str, str]) -> list[dict[str, Any]]:
        url = f"https://{self.store}/admin/api/{self.api_version}/orders/{order_id}/transactions.json"
        response = await self._queue_get(client, url, headers=headers, scope="transactions")
        return [
            {
                "id": str(item.get("id") or ""),
                "kind": str(item.get("kind") or ""),
                "status": str(item.get("status") or ""),
                "amount": str(item.get("amount") or "0"),
                "gateway": str(item.get("gateway") or ""),
            }
            for item in response.json().get("transactions", [])
            if isinstance(item, dict)
        ]

    @staticmethod
    def _next_page_url(link_header: str | None) -> str | None:
        if not link_header:
            return None
        for part in link_header.split(","):
            section = part.strip().split(";")
            if len(section) < 2:
                continue
            target = section[0].strip()
            rel = next((item.strip() for item in section[1:] if item.strip().startswith("rel=")), "")
            if rel != 'rel="next"':
                continue
            if target.startswith("<") and target.endswith(">"):
                return target[1:-1]
        return None

    @staticmethod
    def _external_tracking(order: dict[str, Any]) -> ExternalTracking | None:
        """Detect a shipment/fulfilment booked outside Mumchies OS from Shopify's own REST
        fulfillments array. Picks the most relevant fulfillment (prefers one with a tracking
        number; otherwise the most recently updated) rather than assuming array order."""
        fulfillments = [value for value in (order.get("fulfillments") or []) if isinstance(value, dict)]
        if not fulfillments:
            return None
        with_tracking = [value for value in fulfillments if value.get("tracking_number")]
        candidates = with_tracking or fulfillments
        fulfillment = max(candidates, key=lambda value: str(value.get("updated_at") or ""))

        provider = str(fulfillment.get("tracking_company") or "").strip() or None
        awb = str(fulfillment.get("tracking_number") or "").strip() or None
        status = str(fulfillment.get("shipment_status") or fulfillment.get("status") or "").strip() or None
        tracking_url = str(fulfillment.get("tracking_url") or "").strip() or None
        if not tracking_url and provider and awb:
            template = _KNOWN_TRACKING_URL_TEMPLATES.get(provider.strip().casefold())
            if template:
                tracking_url = template.format(awb=awb)
        if not (provider or awb or status):
            return None
        return ExternalTracking(provider=provider, awb=awb, status=status, tracking_url=tracking_url)

    @staticmethod
    def _payment_type(
        financial_status: str,
        outstanding: Decimal,
        gateways: list[str],
    ) -> str:
        normalized_gateways = {
            " ".join(str(value).casefold().replace("_", " ").replace("-", " ").split())
            for value in gateways
        }
        has_cod_gateway = any(
            value == "cod" or "cash on delivery" in value
            for value in normalized_gateways
        )
        has_payu_gateway = any("payu" in value for value in normalized_gateways)
        if (has_cod_gateway and has_payu_gateway) or (
            financial_status == "partially_paid" and (outstanding > 0 or has_cod_gateway)
        ):
            return "partial_cod"
        if has_cod_gateway or outstanding > 0:
            return "cod"
        return "prepaid"

    @staticmethod
    def _to_order(order: dict[str, Any]) -> ShopifyOrder:
        customer = order.get("customer") or {}
        address = order.get("shipping_address") or {}
        full_name = " ".join(part for part in [customer.get("first_name"), customer.get("last_name")] if part) or address.get("name")
        shopify_name = str(order.get("name") or "").lstrip("#") or None
        order_total = Decimal(str(order.get("current_total_price") or order.get("total_price") or 0))
        financial_status = str(order.get("financial_status") or "").casefold()
        if order.get("total_outstanding") not in (None, ""):
            outstanding = max(Decimal(str(order.get("total_outstanding") or 0)), Decimal("0"))
        elif financial_status in {"pending", "authorized", "partially_paid"}:
            transactions = order.get("_transaction_summary") or []
            captured = sum((Decimal(str(value.get("amount") or 0)) for value in transactions if value.get("status") == "success" and value.get("kind") in {"sale", "capture"}), Decimal("0"))
            refunded = sum((Decimal(str(value.get("amount") or 0)) for value in transactions if value.get("status") == "success" and value.get("kind") == "refund"), Decimal("0"))
            outstanding = max(order_total - captured + refunded, Decimal("0"))
        else:
            outstanding = Decimal("0")
        paid = max(order_total - outstanding, Decimal("0"))
        payment_type = ShopifyService._payment_type(
            financial_status,
            outstanding,
            [str(value) for value in order.get("payment_gateway_names", [])],
        )
        tags = [tag.strip() for tag in order.get("tags", "").split(",") if tag.strip()]
        if "OS_MANUAL_PREPAID" in tags:
            payment_type = "prepaid"
        return ShopifyOrder(
            order_id=str(order["id"]),
            shopify_graphql_id=f"gid://shopify/Order/{order['id']}",
            order_number=shopify_name or str(order.get("order_number", order["id"])),
            shopify_name=shopify_name,
            created_date=order["created_at"],
            cancelled_at=order.get("cancelled_at"),
            shopify_status=order.get("status"),
            customer_name=full_name,
            customer_id=str(customer.get("id")) if customer.get("id") is not None else None,
            customer_orders_count=customer.get("orders_count"),
            phone=order.get("phone") or customer.get("phone") or address.get("phone"),
            email=order.get("email") or customer.get("email"),
            shipping_address=ShippingAddress(
                name=address.get("name"),
                phone=address.get("phone"),
                address=" ".join(filter(None, [address.get("address1"), address.get("address2")])) or None,
                address_line1=address.get("address1"),
                address_line2=address.get("address2"),
                landmark=None,
                city=address.get("city"),
                state=address.get("province"),
                pincode=address.get("zip"),
            ) if address else None,
            products=[OrderProduct(product_name=item.get("title", "Untitled product"), sku=item.get("sku"), quantity=item.get("quantity", 0), weight_grams=item.get("grams"), price=item.get("price", 0)) for item in order.get("line_items", [])],
            total_amount=order.get("total_price", 0),
            order_total=order_total,
            paid_amount=paid,
            outstanding_amount=outstanding,
            cod_collectable_amount=outstanding if payment_type in {"cod", "partial_cod"} else Decimal("0"),
            payment_type=payment_type,
            payment_gateway_names=[str(value) for value in order.get("payment_gateway_names", [])],
            transaction_summary=order.get("_transaction_summary") or [],
            shipping_amount=sum((Decimal(str(line.get("price") or 0)) for line in order.get("shipping_lines", [])), start=Decimal("0")) if order.get("shipping_lines") else None,
            payment_status=order.get("financial_status"),
            fulfillment_status=order.get("fulfillment_status"),
            tags=tags,
            external_tracking=ShopifyService._external_tracking(order),
        )
