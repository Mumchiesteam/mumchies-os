"""Official-provider label preparation and idempotent print-batch management."""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.errors import PyPdfError
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.shiprocket import LabelPrintBatch, LabelPrintBatchItem, ShiprocketShipment
from app.services.delhivery import DelhiveryError, DelhiveryService
from app.services.delhivery_label import DelhiveryLabelError, render_delhivery_label
from app.services.shiprocket import ShiprocketService
from app.services.shopify import ShopifyService
from app.services.courier_platform import LabelFormat, ProviderError, courier_registry

LABEL_DIR = settings.data_dir / "label_batches"
LABEL_DIR.mkdir(parents=True, exist_ok=True)
TARGETS = ((288.0, 432.0), (432.0, 288.0))


class LabelPrintError(RuntimeError):
    pass


def _dimensions(box) -> tuple[float, float]:
    return float(box.width), float(box.height)


def _is_4x6(box) -> bool:
    width, height = _dimensions(box)
    return any(abs(width - target_width) <= 2 and abs(height - target_height) <= 2 for target_width, target_height in TARGETS)


def print_ready_pdf(source: bytes) -> bytes:
    """Preserve content streams; only use an existing validated 4x6 page box."""
    if not source.startswith(b"%PDF"):
        raise LabelPrintError("The provider response is not a PDF.")
    reader = PdfReader(BytesIO(source))
    writer = PdfWriter()
    for page in reader.pages:
        selected_box = next((box for box in (page.cropbox, page.trimbox, page.artbox, page.mediabox) if _is_4x6(box)), None)
        if selected_box is None:
            width, height = _dimensions(page.mediabox)
            raise LabelPrintError(f"Official label page is {width:.0f} x {height:.0f} points; no provider-defined 4 x 6 page box is available for a safe crop.")
        page.mediabox = selected_box
        page.cropbox = selected_box
        writer.add_page(page)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _packing_strip(products):
    """Reserve space outside the carrier artwork. Keep pack size separate from ordered units."""
    if products is None:
        return 0, None
    from reportlab.pdfbase.pdfmetrics import stringWidth
    rows = []
    for item in products:
        title = " ".join(str(item.get("product_name") or "").split())
        qty = item.get("quantity")
        if not title or not isinstance(qty, int) or qty <= 0:
            rows = []
            break
        rows.append((title, str(qty)))
    if not rows:
        rows = [("Check order in OS - item details unavailable", "-")]
    if len(rows) > 9:
        rows = rows[:8] + [("More items - check full order in OS", "-")]
    step = 10 if len(rows) <= 5 else 8
    height = 22 + step * len(rows)
    buf = BytesIO()
    pdf = canvas.Canvas(buf, pagesize=(288, 432))
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawString(10, height - 10, "PRODUCT")
    pdf.drawRightString(278, height - 10, "QTY")
    pdf.line(9, height - 12, 279, height - 12)
    for idx, (title, qty) in enumerate(rows):
        y = height - 11 - step * (idx + 1)
        size = min(step - 1, 239 / max(1, stringWidth(title, "Helvetica", 1)))
        if size < 7:
            # Preserve identifying variants at the end of long product titles.
            start, end = title[:35], title[-24:]
            while start and stringWidth(start + " ... " + end, "Helvetica", 7) > 239:
                start = start[:-1]
            title, size = start + " ... " + end, 7
        pdf.setFont("Helvetica", size)
        pdf.drawString(10, y, title)
        pdf.setFont("Helvetica-Bold", step)
        pdf.drawRightString(278, y, qty)
    pdf.save()
    return height, PdfReader(BytesIO(buf.getvalue())).pages[0]


def _shipment_products(shipment):
    from app.models.order_read_model import OrderReadModel
    from sqlalchemy.orm import object_session
    db = object_session(shipment) if hasattr(shipment, "_sa_instance_state") else None
    if db is None:
        return None
    order = db.get(OrderReadModel, shipment.order_id)
    return (order.products or []) if order else []


def shadowfax_print_ready_pdf(source: bytes, products=None) -> bytes:
    """Use Shadowfax's first 4x6 page and omit its following declaration page."""
    try:
        page = PdfReader(BytesIO(source)).pages[0]
        if page.rotation:
            page.transfer_rotation_to_content()
        box = next((box for box in (page.cropbox, page.trimbox, page.artbox, page.mediabox)
                    if _is_4x6(box)), page.cropbox)
        page.cropbox = box
        if box.width > box.height:
            page.rotate(90)
            page.transfer_rotation_to_content()
        box = page.cropbox
        width, height = _dimensions(box)
        if min(width, height) <= 0:
            raise LabelPrintError("Invalid Shadowfax label dimensions.")
        # Prefer the native SKU table. A raster or unreadable label cannot
        # reliably be classified as missing it, so preserve that page intact.
        try:
            text = "".join((page.extract_text() or "").lower().split())
        except Exception:
            text = ""
        known_missing = ("coid" in text and "customer" in text
                         and not any(key in text for key in ("sku", "qty", "quantity", "productname")))
        strip, overlay = _packing_strip(products if known_missing else None)
        scale = min(288 / width, (432 - strip) / height)
        transform = (Transformation().translate(-float(box.left), -float(box.bottom))
                     .scale(scale).translate((288 - width * scale) / 2, (432 + strip - height * scale) / 2))
        writer = PdfWriter()
        target = writer.add_blank_page(width=288, height=432)
        target.merge_transformed_page(page, transform)
        if overlay is not None:
            target.merge_page(overlay)
        output = BytesIO()
        writer.write(output)
        return output.getvalue()
    except (PyPdfError, IndexError, ValueError, KeyError) as error:
        raise LabelPrintError("Shadowfax returned an empty or invalid PDF label.") from error


async def official_label(shipment: ShiprocketShipment) -> bytes:
    if not shipment.awb:
        raise LabelPrintError("Shipment has no AWB.")
    try:
        return (await courier_registry.get(str(shipment.provider or "shiprocket")).download_label({
            "order_id": shipment.order_id, "provider_order_id": shipment.provider_order_id,
            "shipment_id": shipment.shipment_id, "awb": shipment.awb, "label_url": shipment.label_url,
        })).content
    except ProviderError as error:
        raise LabelPrintError(str(error)) from error


def image_label_to_pdf(source: bytes, label_format: LabelFormat) -> bytes:
    """Convert a provider-defined 4x6 image to a 4x6 PDF without scaling."""
    try:
        image = Image.open(BytesIO(source))
        dpi = image.info.get("dpi")
        if not dpi or not dpi[0] or not dpi[1]:
            raise LabelPrintError("Image label has no DPI metadata; exact 4 x 6 output cannot be guaranteed.")
        width_pt, height_pt = image.width * 72 / float(dpi[0]), image.height * 72 / float(dpi[1])
        target = next(((w, h) for w, h in TARGETS if abs(width_pt - w) <= 2 and abs(height_pt - h) <= 2), None)
        if target is None:
            raise LabelPrintError(f"Image label is {width_pt:.0f} x {height_pt:.0f} points, not an exact 4 x 6 label.")
        target_width, target_height = target
        output = BytesIO()
        pdf = canvas.Canvas(output, pagesize=(target_width, target_height))
        pdf.drawImage(ImageReader(image), 0, 0, width=target_width, height=target_height, preserveAspectRatio=True, anchor="c")
        pdf.showPage(); pdf.save()
        return output.getvalue()
    except LabelPrintError:
        raise
    except Exception as error:
        raise LabelPrintError(f"Provider returned an invalid {label_format.value} label.") from error


class LabelService:
    """Provider-neutral 4x6 thermal-label preparation; backend stays printer-driver agnostic."""
    async def print_ready(self, shipment: ShiprocketShipment) -> bytes:
        if shipment.provider == "delhivery":
            if not shipment.awb: raise LabelPrintError("Shipment has no AWB.")
            try:
                data = await DelhiveryService().label_data(shipment.awb)
                return render_delhivery_label(
                    data,
                    await _matching_shopify_order(shipment.order_id),
                    booked_at=shipment.booked_at,
                )
            except (DelhiveryError, DelhiveryLabelError) as error:
                raise LabelPrintError(str(error)) from error
        try:
            result = await courier_registry.get(str(shipment.provider or "shiprocket")).download_label({
                "order_id": shipment.order_id, "provider_order_id": shipment.provider_order_id,
                "shipment_id": shipment.shipment_id, "awb": shipment.awb, "label_url": shipment.label_url,
            })
        except ProviderError as error:
            raise LabelPrintError(str(error)) from error
        if shipment.provider == "shadowfax":
            source = result.content if result.format == LabelFormat.PDF else image_label_to_pdf(result.content, result.format)
            return shadowfax_print_ready_pdf(source, _shipment_products(shipment))
        if result.format == LabelFormat.PDF:
            return print_ready_pdf(result.content)
        return image_label_to_pdf(result.content, result.format)


async def _matching_shopify_order(order_id: str):
    """Best-effort order lookup to enrich the Delhivery label with price/total/date. Never
    blocks label generation - a lookup failure just means those extra lines are omitted."""
    try:
        orders = await ShopifyService().get_latest_orders()
    except Exception:
        return None
    return next((order for order in orders if order.order_id == order_id), None)


async def _print_ready_page(shipment: ShiprocketShipment) -> bytes:
    """Dispatch per-provider label preparation. Delhivery is rendered natively at 100x150mm from Delhivery's
    own documented packing-slip JSON (no A4 PDF is fetched at all); every other provider
    (Shiprocket) keeps the original official-PDF + box-detection behaviour unchanged."""
    if shipment.provider in {None, "shiprocket"}:
        return print_ready_pdf(await official_label(shipment))
    return await LabelService().print_ready(shipment)


async def create_batch(db: Session, order_ids: list[str], operator: str) -> LabelPrintBatch:
    if not order_ids:
        raise LabelPrintError("Select at least one label.")
    shipments = [db.get(ShiprocketShipment, order_id) for order_id in order_ids]
    if any(shipment is None for shipment in shipments):
        raise LabelPrintError("One or more selected shipments do not exist.")
    providers = {shipment.provider for shipment in shipments if shipment}
    active = db.scalars(
        select(LabelPrintBatchItem).where(
            LabelPrintBatchItem.order_id.in_(order_ids),
            LabelPrintBatchItem.status == "awaiting_confirmation",
        )
    ).first()
    if active:
        raise LabelPrintError("A selected shipment already belongs to an active print batch.")
    for shipment in shipments:
        if shipment.label_print_status != "not_printed":
            raise LabelPrintError("Only labels currently in the Labels to Print queue can be batched.")

    prepared = [await _print_ready_page(shipment) for shipment in shipments]
    writer = PdfWriter()
    for label in prepared:
        for page in PdfReader(BytesIO(label)).pages:
            writer.add_page(page)
    batch_id = uuid4().hex
    path = LABEL_DIR / f"{batch_id}.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    now = datetime.now(timezone.utc)
    batch = LabelPrintBatch(id=batch_id, provider=str(next(iter(providers))) if len(providers) == 1 else "mixed", created_at=now, created_by=operator, status="awaiting_confirmation", pdf_cache_path=str(path))
    db.add(batch)
    for position, shipment in enumerate(shipments):
        shipment.label_print_status = "awaiting_confirmation"
        shipment.last_print_batch_id = batch_id
        db.add(LabelPrintBatchItem(batch_id=batch_id, order_id=shipment.order_id, position=position, status="awaiting_confirmation"))
    db.commit()
    return batch


def confirm_batch(db: Session, batch_id: str, printed_order_ids: set[str], operator: str) -> LabelPrintBatch:
    batch = db.get(LabelPrintBatch, batch_id)
    if batch is None:
        raise LabelPrintError("Print batch not found.")
    if batch.status == "confirmed":
        return batch
    items = db.scalars(select(LabelPrintBatchItem).where(LabelPrintBatchItem.batch_id == batch_id)).all()
    now = datetime.now(timezone.utc)
    for item in items:
        shipment = db.get(ShiprocketShipment, item.order_id)
        if shipment is None:
            continue
        if item.order_id in printed_order_ids:
            if item.status != "printed":
                shipment.label_print_count = int(shipment.label_print_count or 0) + 1
                shipment.label_first_printed_at = shipment.label_first_printed_at or now
                shipment.label_last_printed_at = now
                shipment.label_last_printed_by = operator
            shipment.label_print_status = "printed"
            item.status = "printed"
        else:
            shipment.label_print_status = "not_printed"
            shipment.last_print_batch_id = None
            item.status = "not_printed"
    batch.status = "confirmed"
    batch.confirmed_at = now
    batch.confirmed_by = operator
    db.commit()
    return batch
