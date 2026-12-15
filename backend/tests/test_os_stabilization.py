from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from app.services.courier_platform.base import ProviderError
from app.services.courier_platform.shadowfax_http import ShadowfaxHTTPTransport
from app.services.courier_platform.status import normalize_status
from app.services.label_printing import shadowfax_print_ready_pdf, LabelPrintError
from app.services.ndr_eligibility import is_ndr_eligible
from app.services.ndr_tracking import classify_status
from app.services.shipment_status import derive_operational_status


@pytest.mark.parametrize("size", [(288, 432), (432, 288), (595, 842), (283, 425)])
def test_print_keeps_one_vector_page(size):
    stream = BytesIO()
    pdf = canvas.Canvas(stream, pagesize=size)
    pdf.drawString(15, 20, "AWB123")
    pdf.showPage()
    pdf.drawString(15, 20, "Declaration")
    pdf.save()
    pages = PdfReader(BytesIO(shadowfax_print_ready_pdf(stream.getvalue()))).pages
    assert len(pages) == 1
    assert tuple(pages[0].mediabox) == (0, 0, 288, 432)
    assert pages[0].extract_text().strip() == "AWB123"


def test_invalid_label_is_controlled():
    with pytest.raises(LabelPrintError):
        shadowfax_print_ready_pdf(b"%PDF-corrupt")


@pytest.mark.parametrize("status", ["not delivered", "Undelivered", "Delivery attempt failed"])
def test_failed_delivery_never_closes_case(status):
    assert normalize_status(status).value == "ndr"
    assert classify_status(status) != "delivered"
    assert derive_operational_status(SimpleNamespace(fulfillment_status="fulfilled"), {}, {"latest_status": status}) == "NDR"
    assert is_ndr_eligible(status)
    assert not is_ndr_eligible("Pickup pending", status)
    assert not is_ndr_eligible("Chandrapur")


@pytest.mark.anyio
async def test_shadowfax_reverse_scans_and_wrong_awb_and_html():
    body = {"order_details": {"awb_number": "SF1"}, "tracking_details": [
        {"created": "2026-10-12T11:00:00Z", "status": "Delivered"},
        {"created": "2026-10-12T10:00:00Z", "status": "Out for delivery"}]}
    def respond(request):
        if request.method == "POST":
            assert request.url.path.endswith("/generate_label/")
            return httpx.Response(200, content=b"<html>Login</html>", headers={"Content-Type": "application/pdf"})
        return httpx.Response(200, json=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        transport = ShadowfaxHTTPTransport(token="test", base_url="https://example.invalid/api", client=client)
        assert (await transport.track_shipment({"awb": "SF1"}))["status"] == "Delivered"
        with pytest.raises(ProviderError):
            await transport.track_shipment({"awb": "SF2"})
        with pytest.raises(ProviderError):
            await transport.download_label({"awb": "SF1"})
