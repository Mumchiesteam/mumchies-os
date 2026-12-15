from __future__ import annotations

from contextvars import ContextVar, Token
from copy import deepcopy
from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from app.services.courier_platform.base import ProviderConfigurationError, ProviderError

_outbound_observer: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "shadowfax_outbound_observer", default=None,
)


def set_shadowfax_outbound_observer(observer: Callable[[dict[str, Any]], None]) -> Token:
    return _outbound_observer.set(observer)


def reset_shadowfax_outbound_observer(token: Token) -> None:
    _outbound_observer.reset(token)


class ShadowfaxHTTPTransport:
    """HTTP transport defined by the official Shadowfax Unified API Blueprint.

    The deployment-selected API base URL is accepted only over HTTPS.
    """

    SERVICEABILITY_PATH = "/v1/clients/serviceability/"
    CREATE_ORDER_PATH = "/v3/clients/orders/"
    LABEL_PATH = "/client/generate_label/"

    def __init__(
        self,
        *,
        token: str,
        base_url: str,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 20.0,
        request_observer: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        parsed = urlsplit(base_url.rstrip("/"))
        if parsed.scheme != "https" or not parsed.hostname:
            raise ProviderConfigurationError(
                "SHADOWFAX_BASE_URL must be a valid HTTPS URL.",
                provider="shadowfax",
                operation="configuration",
            )
        if "/clients/orders" in parsed.path.rstrip("/"):
            raise ProviderConfigurationError(
                "SHADOWFAX_BASE_URL must be the API root (for example https://dale.shadowfax.in/api), not the create-order endpoint.",
                provider="shadowfax",
                operation="configuration",
            )
        if not token.strip():
            raise ProviderConfigurationError(
                "SHADOWFAX_TOKEN is not configured.", provider="shadowfax", operation="configuration"
            )
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Token {token.strip()}", "Content-Type": "application/json"}
        self._client = client
        self._timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 10.0))
        self._request_observer = request_observer

    async def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                       json: dict[str, Any] | None = None) -> httpx.Response:
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
        request_url = str(httpx.URL(f"{self._base_url}{path}", params=params))
        try:
            if self._request_observer is not None:
                self._request_observer({
                    "event": "request",
                    "method": method.upper(),
                    "url": request_url,
                    "authorization_attached": "Authorization" in self._headers,
                })
            observer = _outbound_observer.get()
            if observer is not None and method.upper() == "POST" and path == self.CREATE_ORDER_PATH:
                authorization = str(self._headers.get("Authorization") or "")
                observer({
                    "method": method.upper(),
                    "final_url": f"{self._base_url}{path}",
                    "request_header_names": sorted(self._headers),
                    "authorization_scheme": authorization.split(" ", 1)[0] if authorization else None,
                    "json_body": deepcopy(json),
                    "order_details_client_name": ((json or {}).get("order_details") or {}).get("client_name") if isinstance((json or {}).get("order_details"), dict) else None,
                    "captured_at": datetime.now().astimezone().isoformat(),
                })
            response = await client.request(
                method, f"{self._base_url}{path}", headers=self._headers, params=params, json=json,
                timeout=self._timeout,
            )
            if self._request_observer is not None:
                self._request_observer({
                    "event": "response",
                    "method": method.upper(),
                    "url": str(response.request.url),
                    "status": response.status_code,
                    "content_type": response.headers.get("content-type"),
                    "body": response.text,
                    "location": response.headers.get("location"),
                    "headers": {
                        name: response.headers[name]
                        for name in ("server", "via", "cf-ray", "x-request-id", "x-cache")
                        if name in response.headers
                    },
                })
        except httpx.TimeoutException as error:
            raise ProviderError(
                "Shadowfax request timed out. No automatic retry was attempted.",
                provider="shadowfax", operation=method.casefold(), uncertain=method.upper() == "POST",
            ) from error
        except httpx.HTTPError as error:
            raise ProviderError(
                "Shadowfax could not be reached. No automatic retry was attempted.",
                provider="shadowfax", operation=method.casefold(), uncertain=method.upper() == "POST",
            ) from error
        finally:
            if owns_client:
                await client.aclose()
        return response

    @staticmethod
    def _json(response: httpx.Response, operation: str) -> Any:
        try:
            payload = response.json()
        except ValueError as error:
            raise ProviderError(
                "Shadowfax returned a non-JSON response.", provider="shadowfax", operation=operation
            ) from error
        if response.status_code >= 400:
            message = payload.get("message") or payload.get("responseMsg") or payload.get("detail") if isinstance(payload, dict) else None
            raise ProviderError(
                str(message or f"Shadowfax rejected the request with HTTP {response.status_code}."),
                provider="shadowfax", operation=operation, http_status=response.status_code,
            )
        return payload

    async def authenticate(self) -> bool:
        response = await self._request(
            "GET", self.SERVICEABILITY_PATH,
            params={"service": "customer_delivery", "page": 1, "count": 1, "pincodes": "560077"},
        )
        payload = self._json(response, "authenticate")
        return response.status_code == 200 and isinstance(payload, list)

    async def serviceability(self, request: dict[str, Any]) -> dict[str, Any]:
        pincode = str(request.get("delivery_pincode") or "").strip()
        if not (pincode.isdigit() and len(pincode) == 6):
            raise ProviderError("A valid six-digit delivery pincode is required.", provider="shadowfax", operation="serviceability")
        response = await self._request(
            "GET", self.SERVICEABILITY_PATH,
            params={"service": "customer_delivery", "page": 1, "count": 1, "pincodes": pincode},
        )
        payload = self._json(response, "serviceability")
        records = payload if isinstance(payload, list) else []
        match = next((item for item in records if isinstance(item, dict) and str(item.get("code")) == pincode), None)
        services = match.get("services") if isinstance(match, dict) and isinstance(match.get("services"), list) else []
        return {
            "serviceable": bool(match),
            "service_id": str(services[0]) if services else "shadowfax-direct",
            "courier_name": "Shadowfax Direct",
            "service_type": str(services[0]) if services else None,
            "reason": None if match else "Shadowfax does not list this pincode for customer delivery.",
            "provider_response": payload,
            "http_status": response.status_code,
        }

    @staticmethod
    def _validate_booking_payload(request: dict[str, Any]) -> None:
        required = ("order_type", "order_details", "customer_details", "pickup_details", "product_details")
        missing = [field for field in required if not request.get(field)]
        order_type = request.get("order_type")
        return_field = "rts_details" if order_type == "marketplace" else "rto_details"
        if not request.get(return_field):
            missing.append(return_field)
        if order_type not in {"marketplace", "warehouse"}:
            missing.append("order_type=marketplace|warehouse")
        if missing:
            raise ProviderError(
                f"Shadowfax booking payload is missing official required fields: {', '.join(missing)}.",
                provider="shadowfax", operation="booking",
            )

    async def create_booking(self, request: dict[str, Any]) -> dict[str, Any]:
        self._validate_booking_payload(request)
        response = await self._request("POST", self.CREATE_ORDER_PATH, json=request)
        payload = self._json(response, "booking")
        if not isinstance(payload, dict):
            raise ProviderError("Shadowfax returned an invalid booking response.", provider="shadowfax", operation="booking", uncertain=True)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if str(payload.get("message") or "").casefold() != "success":
            # The documented duplicate response is HTTP 200 and exposes its AWB
            # at the top level. Preserve it for guarded recovery.
            duplicate_awb = payload.get("AWB")
            if duplicate_awb:
                return {
                    # COID is the client_order_id, not a Shadowfax-generated ID.
                    "provider_order_id": None,
                    "shipment_id": str(duplicate_awb), "awb": str(duplicate_awb),
                    "status": "new", "provider_response": payload, "http_status": response.status_code,
                }
            raise ProviderError(
                str(payload.get("errors") or payload.get("message") or "Shadowfax rejected the booking."),
                provider="shadowfax", operation="booking", http_status=response.status_code,
            )
        def first_text(*values: object) -> str | None:
            return next((str(value).strip() for value in values if str(value or "").strip()), None)

        # Unified API responses have appeared with both nested and top-level
        # wrappers.  Require both immutable provider order identity and AWB;
        # anything less is an ambiguous create and must never be persisted as success.
        awb = first_text(data.get("awb_number"), data.get("awb"), payload.get("awb_number"), payload.get("awb"), payload.get("AWB"))
        provider_order_id = first_text(data.get("id"), data.get("order_id"), data.get("order_uuid"), payload.get("id"), payload.get("order_id"), payload.get("order_uuid"))
        shipment_id = first_text(data.get("shipment_id"), data.get("shipment_uuid"), payload.get("shipment_id"), payload.get("shipment_uuid"))
        if not provider_order_id or not awb:
            raise ProviderError(
                "Shadowfax create response omitted a confirmed provider order ID or AWB; reconcile before retrying.",
                provider="shadowfax", operation="booking", http_status=response.status_code, uncertain=True,
            )
        return {
            "provider_order_id": provider_order_id,
            "shipment_id": shipment_id,
            "awb": awb,
            "status": str(data.get("status") or "new"),
            "tracking_url": str(data.get("customer_track_url") or "") or None,
            "service": str((data.get("order_details") or {}).get("order_service") or "") or None,
            "provider_response": payload,
            "http_status": response.status_code,
        }

    async def find_booking(self, merchant_order_id: str) -> dict[str, Any] | None:
        raise ProviderConfigurationError(
            "The official Shadowfax specification does not document lookup by client_order_id. Reconcile using a known AWB.",
            provider="shadowfax", operation="reconciliation",
        )

    @staticmethod
    async def _fetch_document(url: str) -> httpx.Response:
        try:
            parsed = httpx.URL(url)
            host = parsed.host
            approved = (host == "storage.googleapis.com" or host.endswith(".storage.googleapis.com")
                        or host.endswith(".shadowfax.in")
                        or (host.endswith(".amazonaws.com") and "s3" in host.split(".")))
            if not approved or parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.userinfo:
                raise ProviderError("Untrusted Shadowfax label URL.", provider="shadowfax", operation="label")
            async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
                async with client.stream("GET", parsed) as download:
                    if download.status_code != 200:
                        raise ProviderError("Shadowfax label download failed.", provider="shadowfax",
                                            operation="label", http_status=download.status_code)
                    content = bytearray()
                    async for chunk in download.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 12 * 1024 * 1024:
                            raise ProviderError("Shadowfax label exceeds 12 MB.", provider="shadowfax", operation="label")
                    return httpx.Response(200, content=bytes(content))
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
            raise ProviderError("Could not fetch Shadowfax label.", provider="shadowfax", operation="label") from error

    async def generate_label(self, awb_number: str) -> tuple[bytes, str]:
        """Retrieve the official label for an existing AWB only."""
        awb = awb_number.strip()
        if not awb:
            raise ProviderError("Shadowfax label generation requires an AWB.", provider="shadowfax", operation="label")
        response = await self._request(
            "POST", self.LABEL_PATH,
            json={"awb_number": awb, "file_type": "pdf", "include_sku_details": False},
        )
        if response.status_code >= 400:
            self._json(response, "label")
        # The current endpoint returns data.label_url. Legacy accounts may
        # still stream the file directly. Never forward the courier token.
        if response.content.lstrip().startswith(b"{"):
            payload = self._json(response, "label")
            data = payload.get("data") if isinstance(payload, dict) else None
            url = str(data.get("label_url") or "").strip() if isinstance(data, dict) else ""
            if not url:
                raise ProviderError("Shadowfax did not provide a label URL.", provider="shadowfax", operation="label")
            response = await self._fetch_document(url)
        # The documented endpoint can send a PDF as a generic download (or with
        # MIME parameters).  Trust a PDF only when its signature confirms it;
        # this keeps the adapter strict without rejecting the provider's valid
        # binary response merely because of its HTTP header.
        content = response.content
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
        if content.lstrip().startswith(b"%PDF-"):
            content = content.lstrip()
            content_type = "application/pdf"
        elif content.startswith(b"\x89PNG\r\n\x1a\n"):
            content_type = "image/png"
        elif content.startswith(b"\xff\xd8\xff"):
            content_type = "image/jpeg"
        else:
            raise ProviderError("Shadowfax returned no printable label for this AWB.", provider="shadowfax", operation="label")
        return content, content_type

    async def track_shipment(self, shipment: dict[str, Any]) -> dict[str, Any]:
        awb = str(shipment.get("awb") or "").strip()
        if not awb:
            raise ProviderError("Shadowfax tracking requires an AWB.", provider="shadowfax", operation="tracking")
        response = await self._request("GET", f"/v4/clients/orders/{awb}/track/")
        payload = self._json(response, "tracking")
        if not isinstance(payload, dict) or not isinstance(payload.get("order_details"), dict):
            raise ProviderError("Shadowfax returned an invalid tracking response.", provider="shadowfax", operation="tracking")
        order = payload["order_details"]
        events = payload.get("tracking_details") if isinstance(payload.get("tracking_details"), list) else []
        returned_awb = str(order.get("awb_number") or order.get("awb") or "").strip()
        if returned_awb and returned_awb.casefold() != awb.casefold():
            raise ProviderError("Shadowfax returned a different AWB.", provider="shadowfax", operation="tracking")

        def scan_time(event):
            try:
                return datetime.fromisoformat(str(event.get("created")).replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError, OSError):
                return float("-inf")

        latest = max((item for item in reversed(events) if isinstance(item, dict)), key=scan_time, default={})
        timestamp = latest.get("created")
        parsed_timestamp = None
        if timestamp:
            try: parsed_timestamp = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
            except ValueError: parsed_timestamp = None
        return {
            "status": str(order.get("status_display") or order.get("status") or latest.get("status") or latest.get("status_display") or latest.get("status_id") or ""),
            "client_order_id": str(order.get("client_order_id") or order.get("order_id") or order.get("reference_id") or "") or None,
            "provider_order_id": str(order.get("id") or order.get("order_uuid") or "") or None,
            "awb": str(order.get("awb_number") or order.get("awb") or awb),
            "latest_scan": str(latest.get("location") or "") or None,
            "timestamp": parsed_timestamp,
            "tracking_url": str(order.get("customer_track_url") or "") or None,
            "remarks": str(latest.get("remarks") or "") or None,
            "provider_response": payload,
        }

    async def list_ndr_shipments(self) -> list[dict[str, Any]]:
        """Fetch current Shadowfax orders and retain delivery-failure/NDR records."""
        rows: list[dict[str, Any]] = []
        page = 1
        while True:
            response = await self._request(
                "GET", "/v3/clients/orders/", params={"page": page, "count": 100}
            )
            payload = self._json(response, "list_ndr_shipments")
            values = payload.get("results") or payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(values, list):
                raise ProviderError(
                    "Shadowfax returned an invalid order-list response.",
                    provider="shadowfax", operation="list_ndr_shipments",
                )
            for item in values:
                if not isinstance(item, dict):
                    continue
                text = " ".join(str(item.get(key) or "") for key in (
                    "status", "status_display", "failure_reason", "ndr_reason", "remarks"
                )).casefold()
                if any(marker in text for marker in ("ndr", "undeliver", "not delivered", "delivery failed")):
                    rows.append(item)
            if not values or (isinstance(payload, dict) and not payload.get("next")):
                return rows
            page += 1

    async def cancel_booking(self, shipment: dict[str, Any]) -> dict[str, Any]:
        request_id = str(shipment.get("awb") or shipment.get("provider_order_id") or "").strip()
        if not request_id:
            raise ProviderError("Shadowfax cancellation requires an AWB or client order ID.", provider="shadowfax", operation="cancellation")
        response = await self._request(
            "POST", "/v3/clients/orders/cancel/",
            json={"request_id": request_id, "cancel_remarks": "Request cancelled by customer"},
        )
        payload = self._json(response, "cancellation")
        if not isinstance(payload, dict):
            raise ProviderError("Shadowfax returned an invalid cancellation response.", provider="shadowfax", operation="cancellation")
        code = payload.get("responseCode")
        message = str(payload.get("responseMsg") or "")
        cancelled = code == 200 and message in {
            "Request has been marked as cancelled",
            "The request is already in its cancellation phase",
        }
        return {
            "cancelled": cancelled,
            "status": "cancelled" if cancelled else "queued" if code == 304 else "rejected",
            "message": message,
            "provider_response": payload,
        }

    async def download_label(self, shipment: dict[str, Any]) -> tuple[bytes, str, str | None]:
        awb = str(shipment.get("awb") or "").strip()
        content, content_type = await self.generate_label(awb)
        return content, content_type, None
