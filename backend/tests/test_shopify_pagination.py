from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import services
from app.services.shopify import ShopifyService


class _FakeResponse:
    def __init__(self, orders: list[dict[str, object]], link: str | None = None) -> None:
        self._orders = orders
        self.headers = {"link": link} if link else {}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return {"orders": self._orders}


class _FakeClient:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, object, object]] = []

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        return None

    async def get(self, url: str, params=None, headers=None):  # noqa: ANN001
        self.requests.append((url, params, headers))
        return self.responses.pop(0)


@pytest.mark.anyio
async def test_shopify_service_follows_link_header_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services.shopify.settings, "shopify_store", "store.myshopify.com")
    monkeypatch.setattr(services.shopify.settings, "shopify_client_id", "client-id")
    monkeypatch.setattr(services.shopify.settings, "shopify_client_secret", "client-secret")
    monkeypatch.setattr(services.shopify.settings, "shopify_api_version", "2025-07")
    monkeypatch.setattr(ShopifyService, "_get_access_token", lambda self: __import__("asyncio").sleep(0, result="token"))

    recent = datetime.now(timezone.utc)
    first = _FakeResponse(
        [{"id": 1, "name": "1001", "order_number": 1, "created_at": recent.replace(tzinfo=None).isoformat(), "line_items": []}],
        '<https://store.myshopify.com/admin/api/2025-07/orders.json?page_info=abc>; rel="next"',
    )
    second = _FakeResponse(
        [{"id": 2, "name": "1002", "order_number": 2, "created_at": (recent - timedelta(days=1)).isoformat(), "line_items": []}],
    )
    fake_client = _FakeClient([first, second])
    monkeypatch.setattr("app.services.shopify.httpx.AsyncClient", lambda timeout: fake_client)
    monkeypatch.setattr(ShopifyService, "_enrich_repeat_customer_history", lambda self, orders: __import__("asyncio").sleep(0))

    orders = await ShopifyService().get_latest_orders()

    assert [order.order_id for order in orders] == ["1", "2"]
    assert len(fake_client.requests) == 2
    assert fake_client.requests[0][1]["limit"] == "250"
    assert "created_at_min" in fake_client.requests[0][1]
    assert fake_client.requests[1][1] is None
    assert fake_client.requests[0][2]["X-Shopify-Access-Token"] == "token"


@pytest.mark.anyio
async def test_unfulfilled_reconciliation_query_has_no_date_cutoff_and_paginates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services.shopify.settings, "shopify_store", "store.myshopify.com")
    monkeypatch.setattr(services.shopify.settings, "shopify_client_id", "client-id")
    monkeypatch.setattr(services.shopify.settings, "shopify_client_secret", "client-secret")
    monkeypatch.setattr(services.shopify.settings, "shopify_api_version", "2025-07")
    monkeypatch.setattr(ShopifyService, "_get_access_token", lambda self: __import__("asyncio").sleep(0, result="token"))
    first = _FakeResponse(
        [{"id": 1, "name": "316999", "created_at": "2026-07-31T10:00:00Z", "line_items": []}],
        '<https://store.myshopify.com/admin/api/2025-07/orders.json?page_info=older>; rel="next"',
    )
    second = _FakeResponse(
        [{"id": 2, "name": "316167", "created_at": "2026-05-14T10:00:00Z", "line_items": []}],
    )
    fake_client = _FakeClient([first, second])
    monkeypatch.setattr("app.services.shopify.httpx.AsyncClient", lambda timeout: fake_client)

    orders = await ShopifyService().get_active_unfulfilled_orders()

    assert [order.order_number for order in orders] == ["316999", "316167"]
    assert fake_client.requests[0][1]["fulfillment_status"] == "unfulfilled"
    assert "created_at_min" not in fake_client.requests[0][1]
    assert fake_client.requests[1][1] is None


@pytest.mark.anyio
async def test_dashboard_reporting_query_is_bounded_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services.shopify.settings, "shopify_store", "dashboard.myshopify.com")
    monkeypatch.setattr(services.shopify.settings, "shopify_client_id", "client-id")
    monkeypatch.setattr(services.shopify.settings, "shopify_client_secret", "client-secret")
    monkeypatch.setattr(services.shopify.settings, "shopify_api_version", "2025-07")
    monkeypatch.setattr(ShopifyService, "_get_access_token", lambda self: __import__("asyncio").sleep(0, result="token"))
    monkeypatch.setattr(ShopifyService, "_enrich_repeat_customer_history", lambda self, orders: __import__("asyncio").sleep(0))
    ShopifyService._reporting_orders_cache.clear()
    fake_client = _FakeClient([_FakeResponse([{"id": 9, "name": "1009", "order_number": 9, "created_at": "2026-08-09T05:00:00Z", "line_items": []}])])
    monkeypatch.setattr("app.services.shopify.httpx.AsyncClient", lambda timeout: fake_client)
    start = datetime(2026, 8, 8, 18, 30, tzinfo=timezone.utc)
    end = datetime(2026, 8, 9, 18, 30, tzinfo=timezone.utc)

    first = await ShopifyService().get_orders_created_between(start, end)
    second = await ShopifyService().get_orders_created_between(start, end)

    assert [value.order_id for value in first] == ["9"]
    assert [value.order_id for value in second] == ["9"]
    assert len(fake_client.requests) == 1
    assert fake_client.requests[0][1]["created_at_min"] == start.isoformat()
    assert fake_client.requests[0][1]["created_at_max"] == end.isoformat()


@pytest.mark.anyio
async def test_queue_uses_authoritative_partial_cod_balance_without_transaction_fanout(monkeypatch):
    import asyncio
    monkeypatch.setattr(ShopifyService, "_get_access_token", lambda self: asyncio.sleep(0, result="token"))
    recent = datetime.now(timezone.utc).isoformat()
    rows = [{"id": 1, "name": "1001", "created_at": recent, "financial_status": "partially_paid",
             "total_price": "578", "total_outstanding": "479", "line_items": []}]
    fake = _FakeClient([_FakeResponse(rows)])
    monkeypatch.setattr("app.services.shopify.httpx.AsyncClient", lambda timeout: fake)
    orders = await ShopifyService(store="store.myshopify.com", api_version="2025-07")._fetch_orders_for_enrichment(include_transactions=True)
    assert len(fake.requests) == 1
    assert orders[0].payment_type == "partial_cod"
    assert orders[0].paid_amount == 99
    assert orders[0].cod_collectable_amount == 479


@pytest.mark.anyio
async def test_queue_retries_rate_limited_read(monkeypatch):
    import asyncio
    import httpx
    request = httpx.Request("GET", "https://store.myshopify.com/admin/api/2025-07/orders.json")
    responses = [httpx.Response(429, headers={"Retry-After": "1"}, request=request),
                 httpx.Response(200, json={"orders": []}, request=request)]
    fake = _FakeClient(responses)
    delays = []

    async def wait(delay):
        delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", wait)
    response = await ShopifyService._queue_get(fake, str(request.url), headers={}, scope="orders")
    assert response.status_code == 200
    assert delays == [1.0]
    assert len(fake.requests) == 2
