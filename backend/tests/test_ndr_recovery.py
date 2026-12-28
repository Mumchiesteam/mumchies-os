from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import httpx
from app.services.ndr_recovery import eligible_case, live_eligible, key, response_state

NOW = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)

def case(**kw):
    attrs = dict(provider="shiprocket", awb="1234567890", source_lifecycle="active", current_status="new",
        resolution_outcome=None, tracking_classification="unknown", last_synced_at=NOW,
        last_provider_update_at=NOW, courier_contacted_at=None, delivery_attempts=1,
        failure_reason="Consignee Uncontactable")
    return SimpleNamespace(**(attrs | kw))

def test_safe_policy():
    assert eligible_case(case(), NOW)
    for reason in ["Customer Refused", "Wrong Address", "COD Not Ready", "Customer Asked For Future Delivery", "Maximum attempts reached", "Pickup not attempted"]:
        assert not eligible_case(case(failure_reason=reason), NOW)
    assert not eligible_case(case(last_synced_at=NOW-timedelta(days=4)), NOW)
    assert not eligible_case(case(tracking_classification="rto_in_progress"), NOW)
    assert not eligible_case(case(current_status="resolved"), NOW)
    assert not eligible_case(case(courier_contacted_at=NOW), NOW)
    assert not eligible_case(case(delivery_attempts=3), NOW)

def test_shiprocket_identity_and_current_status():
    raw = {"tracking_data":{"shipment_track":[{"awb_code":"1234567890","current_status":"Undelivered"}]}}
    result = SimpleNamespace(provider="shiprocket", terminal=False, raw_response=raw)
    assert live_eligible(case(), result, NOW)
    result.raw_response["tracking_data"]["shipment_track"][0]["current_status"] = "Out For Delivery"
    assert not live_eligible(case(), result, NOW)
    result.raw_response["tracking_data"]["shipment_track"][0].update(current_status="Undelivered",awb_code="99999999")
    assert not live_eligible(case(), result, NOW)

def test_shadowfax_live_hold_only():
    result = SimpleNamespace(provider="shadowfax", terminal=False, latest_tracking_at=NOW,
        raw_response={"provider_response":{"order_details":{"awb_number":"1234567890","status":"nc"}}})
    assert live_eligible(case(provider="shadowfax"), result, NOW)
    result.raw_response["provider_response"]["order_details"]["status"]="reopen_ndr"
    assert not live_eligible(case(provider="shadowfax"), result, NOW)

def test_delhivery_requires_eligible_pending_nsl():
    row = {"AWB":"1234567890","Status":{"Status":"Pending","StatusCode":"EOD-74",
        "Instructions":"Consignee Unavailable","StatusDateTime":NOW.isoformat()}}
    result = SimpleNamespace(provider="delhivery", terminal=False, raw_response={"raw":{"ShipmentData":[{"Shipment":row}]}})
    assert live_eligible(case(provider="delhivery"), result, NOW)
    row["Status"]["StatusCode"]="EOD-777"
    assert not live_eligible(case(provider="delhivery"), result, NOW)

def test_submission_receipts_and_keys():
    assert key("shiprocket","SF12345","redelivery") == key("shiprocket","sf12345","redelivery")
    assert key("shiprocket","123456","redelivery") != key("shiprocket","123456","escalation")
    assert response_state("shiprocket",httpx.Response(202,json={"status":"Data Updated Sucessfully"}))[0]=="redelivery_accepted"
    assert response_state("delhivery",httpx.Response(201,json={"request_id":"UPL1234"}))==("redelivery_submitted","UPL1234")
    assert response_state("shadowfax",httpx.Response(200,json={"message":"Request accepted."}))[0]=="redelivery_accepted"
    assert response_state("shadowfax",httpx.Response(200,json={"message":"error"}))[0]=="uncertain"
    assert response_state("shiprocket",httpx.Response(503))[0]=="uncertain"
