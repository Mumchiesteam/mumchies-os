from app.services.shopify import ShopifyService

def test_graphql_address_mapping_preserves_rest_contract():
    address = {"customer_name": "Test Customer", "address_line1": "Test street", "city": "Bangalore", "state": "Karnataka", "pincode": "560001"}
    rest = ShopifyService._shopify_address(address)
    graphql = ShopifyService._graphql_shipping_address(address)
    assert graphql["firstName"] == "Test"
    assert graphql["lastName"] == "Customer"
    assert "first_name" not in graphql and "last_name" not in graphql
    assert rest["first_name"] == "Test" and rest["last_name"] == "Customer"
    assert {k: v for k, v in graphql.items() if k not in {"firstName", "lastName"}} == {k: v for k, v in rest.items() if k not in {"first_name", "last_name"}}
