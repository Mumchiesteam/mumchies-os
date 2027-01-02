from decimal import Decimal

import pytest

from app.schemas.orders import ShopifyOrder
from app.services.shopify import ShopifyService


def order(number: int, customer_id: str | None = None) -> ShopifyOrder:
    return ShopifyOrder(order_id=str(number), order_number=str(number), created_date="2026-08-22T00:00:00Z", customer_id=customer_id, products=[], total_amount=Decimal("1"), tags=[])


@pytest.mark.anyio
async def test_repeat_history_is_batched_not_n_plus_one(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict] = []

    async def graphql(_self, _query, variables):
        calls.append(variables)
        return {"orders": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}

    monkeypatch.setattr(ShopifyService, "graphql", graphql)
    rows = [order(value, str(value)) for value in range(501)]
    assert await ShopifyService()._repeat_history_rows(rows) == []
    assert len(calls) == 3


@pytest.mark.anyio
@pytest.mark.parametrize("invalid_oldest", [
    {"cancelledAt": "2026-07-02T00:00:00Z"},
    {"test": True},
    {"tags": [" Test Order "]},
])
@pytest.mark.parametrize("has_valid_prior", [True, False])
async def test_invalid_oldest_purchase_does_not_mask_valid_history(
    monkeypatch: pytest.MonkeyPatch, invalid_oldest: dict, has_valid_prior: bool,
):
    current = order(334242, "7")

    def row(number: int, date: str, **updates):
        return {
            "id": f"gid://shopify/Order/{number}", "createdAt": date,
            "customer": {"id": "gid://shopify/Customer/7"},
            "cancelledAt": None, "test": False, "tags": [],
            **updates,
        }

    current_row = row(334242, current.created_date)
    prior_row = row(327809, "2026-08-17T00:00:00Z")
    invalid_row = row(327807, "2026-08-16T00:00:00Z", **invalid_oldest)
    newer_cancelled = row(327844, "2026-08-18T00:00:00Z", cancelledAt="2026-08-19T00:00:00Z")
    calls = []

    async def graphql(_self, _query, variables):
        calls.append(variables["after"])
        if variables["after"] is None:
            return {"orders": {
                "nodes": [current_row, newer_cancelled] + ([prior_row] if has_valid_prior else []),
                "pageInfo": {"hasNextPage": True, "endCursor": "page2"},
            }}
        return {"orders": {"nodes": [invalid_row], "pageInfo": {"hasNextPage": False}}}

    monkeypatch.setattr(ShopifyService, "graphql", graphql)
    await ShopifyService()._enrich_repeat_customer_history([current])
    assert current.is_repeat_customer is has_valid_prior
    assert current.customer_orders_count == (2 if has_valid_prior else 1)
    assert calls == [None, "page2"]
