"""Read-only OS feed and reversible, immutable shipment source batches."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import threading
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from zipfile import ZipFile
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Query
from starlette.concurrency import run_in_threadpool
from sqlalchemy import (
    Table,
    MetaData,
    Column,
    Integer,
    String,
    LargeBinary,
    Boolean,
    JSON,
    select,
    func,
    case,
    update,
    insert,
    text,
)
from sqlalchemy.exc import IntegrityError
from app.db.session import get_db
from app.models.shiprocket import ShiprocketShipment as S
from app.models.shipment_event import ShipmentEvent as E
from app.models.ndr import NDRCase as N
from app.models.order_read_model import OrderReadModel as O
from app.models.courier_issue import CourierIssue

IST = timezone(timedelta(hours=5, minutes=30))
PLATFORMS = ("Shiprocket", "Shadowfax", "Delhivery")
LIMIT = 6_000_000
lock = threading.Lock()
meta = MetaData()
batches = Table(
    "courier_source_batches",
    meta,
    Column("id", Integer, primary_key=True),
    Column("digest", String(64), unique=True, nullable=False),
    Column("filename", String(240), nullable=False),
    Column("source", String(32), nullable=False),
    Column("uploaded", String(40), nullable=False),
    Column("author", String(160), nullable=False),
    Column("count", Integer, nullable=False),
    Column("active", Boolean, nullable=False),
    Column("mapping", JSON, nullable=False),
    Column("original", LargeBinary, nullable=False),
)
entries = Table(
    "courier_source_entries",
    meta,
    Column("id", Integer, primary_key=True),
    Column("batch", Integer, index=True, nullable=False),
    Column("fields", JSON, nullable=False),
)


def access(request: Request):
    user = getattr(request.state, "auth_user", None)
    if getattr(user, "role", None) not in ("owner", "admin", "operator"):
        raise HTTPException(403, "OS access required.")
    return user


def admin(user=Depends(access)):
    if user.role == "operator":
        raise HTTPException(403, "Owner or admin access required.")
    return user


def storage(db=Depends(get_db)):
    # Independent additive tables. No changes to booking, NDR or order tables.
    engine = db.get_bind()
    with lock:
        if not getattr(engine, "_courier_sources_ready", False):
            with engine.begin() as conn:
                if engine.dialect.name == "postgresql":
                    conn.execute(text("SELECT pg_advisory_xact_lock(619833043)"))
                meta.create_all(conn)
            engine._courier_sources_ready = True
    return db


router = APIRouter(prefix="/courier-performance", dependencies=[Depends(access)])
FIELDS = {
    "awb": "awb number|awb no|waybill|waybill number|tracking id|tracking number|awb code|airway bill|awb id|waybill no|awb num|air waybill no",
    "order": "order id|order number|order no|channel order id|client order id|reference no|client reference id|seller order id|merchant order id",
    "partner": "shiprocket partner|courier name|shipping partner|shipping provider|courier|courier partner|carrier|courier company|courier company name",
    "booked": "booked at|booking date|ship date|shipment date|created at|awb assigned date|order date|order created at|shipment created at|awb date|order created date",
    "status": "current status|shipment status|latest status|order status|tracking status|delivery status",
    "asof": "status updated|updated at|last updated|last status update|status date|last update date|event date|last scan date",
    "pickup": "pickup date|picked up at|actual pickup date|pickup datetime|pick up date|first pickup date|pickup time|picked up date",
    "due": "edd|estimated delivery date|expected delivery date|promised delivery date|original edd|promise date|promised date|sla date",
    "delivered": "delivered at|delivery date|delivered date|actual delivery date|delivery datetime",
    "reason": "failure reason|exception reason|remarks|last remarks|status remarks|rto reason|exception|undelivered reason",
    "ndr": "ndr recorded|ndr flag|ndr date|ndr count|first ndr date|ndr attempts|is ndr|ndr reason",
    "failed": "pickup failed|missing scan|pickup scan failed|pickup failure|pickup scan failure",
    "charge": "total billed|total charges|shipping charges|total freight|courier charges|total charge|freight charges|freight|total shipping charges|total amount charged|total cost",
    "payment": "payment mode|payment type|payment method|mode of payment|order type",
    "cod": "expected cod|cod amount|cod collectible|cod collectable|cod value|collectible amount|cash to collect|cod to collect",
    "paid": "total remitted|cod remitted|remitted amount|remittance amount|amount remitted|cod paid|cod remittance amount|settled amount|amount transferred",
    "utr": "utr reference|utr number|utr no|remittance id|transaction reference|bank reference|remittance reference",
}


def clean(v):
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v if v is not None else "").replace("\x00", "").strip()


def norm(v):
    return re.sub("[^a-z0-9]", "", clean(v).lower())


def stamp(v):
    if isinstance(v, datetime):
        return (v.astimezone(IST) if v.tzinfo else v).isoformat()[:19]
    if isinstance(v, date):
        return v.isoformat()
    s = clean(v)
    try:
        return stamp(
            date.fromisoformat(s) if len(s) == 10 else datetime.fromisoformat(s)
        )
    except ValueError:
        pass
    s = re.sub(r"\s+", " ", s.replace("/", "-").replace(",", " ").strip())
    for fmt in (
        "%d-%m-%Y",
        "%d-%b-%Y",
        "%d %b %Y",
        "%Y-%m-%d",
        "%d-%m-%y",
        "%d %B %Y",
        "%d-%b-%y",
        "%d %b %y",
        "%b %d %Y",
    ):
        for t in ("", " %H:%M:%S", " %H:%M", " %I:%M %p", " %I:%M:%S %p"):
            try:
                return datetime.strptime(s, fmt + t).isoformat()[: 19 if t else 10]
            except ValueError:
                pass
    raise ValueError("use DD-MM-YYYY or ISO dates")


def normalize(values):
    row = {}
    for key, v in values.items():
        s = clean(v)
        if key not in FIELDS or s.lower() in (
            "",
            "-",
            "--",
            "n/a",
            "null",
            "none",
            "nan",
            "na",
        ):
            continue
        if len(s) > (800 if key == "reason" else 160):
            raise ValueError(f"{key} is too long")
        if key == "awb":
            s = s.upper().strip("'")
            if (
                not re.fullmatch(r"[A-Z0-9][A-Z0-9._/-]{0,127}", s)
                or re.fullmatch(r"[\d.]+E[+-]?\d+", s)
                or (isinstance(v, (float, int)) and len(s) > 15)
            ):
                raise ValueError("store the complete AWB as text")
        if key in ("pickup", "delivered", "asof", "booked", "due"):
            try:
                s = stamp(v)
            except ValueError as err:
                raise ValueError(f"{key} date — {err}") from err
        if key in ("charge", "cod", "paid"):
            try:
                amount = Decimal(re.sub(r"(?i)inr|rs\.?|[₹,\s]", "", s))
                if (
                    not amount.is_finite()
                    or amount < 0
                    or amount > 100000000
                    or amount.as_tuple().exponent < -2
                ):
                    raise ValueError
                s = float(amount)
            except (InvalidOperation, ValueError):
                raise ValueError(f"invalid {key} amount")
        if key in ("ndr", "failed"):
            flag = s.lower()
            if (
                key == "ndr"
                and not isinstance(v, date)
                and not re.fullmatch(r"[\d.]+|yes|no|true|false|y|n|ndr", flag)
                and not values.get("reason")
            ):
                row["reason"] = s
            s = flag not in (
                "no",
                "n",
                "false",
                "not applicable",
                "nil",
            ) and not re.fullmatch(r"0+(\.0+)?", flag)
        row[key] = s
    if not row.get("awb") or len(row) < 2:
        raise ValueError("include AWB and at least one other field")
    if (
        row.get("delivered")
        and row.get("pickup")
        and row["delivered"][:10] < row["pickup"][:10]
    ):
        raise ValueError("delivery precedes pickup")
    return row


@contextmanager
def workbook(raw, name, sheet):
    if name.lower().endswith(".xlsx"):
        from openpyxl import load_workbook

        with ZipFile(io.BytesIO(raw)) as z:
            if (
                len(z.filelist) > 200
                or sum(f.file_size for f in z.filelist) > 40_000_000
                or any(
                    f.filename.endswith("sharedStrings.xml") and f.file_size > 6_000_000
                    for f in z.filelist
                )
            ):
                raise ValueError("Workbook too large. Export a smaller CSV.")
        book = load_workbook(
            io.BytesIO(raw), read_only=True, data_only=True, keep_links=False
        )
        try:
            ws = book.worksheets[sheet]
            if (ws.max_column or 0) > 300:
                raise ValueError("Remove unused columns beyond 300.")
            yield [w.title for w in book.worksheets], ws.iter_rows(values_only=True)
        finally:
            book.close()
    elif name.lower().endswith(".xls"):
        import xlrd

        book = xlrd.open_workbook(file_contents=raw, on_demand=True)
        try:
            ws = book.sheet_by_index(sheet)

            def cells():
                for i in range(ws.nrows):
                    yield [
                        xlrd.xldate_as_datetime(c.value, book.datemode)
                        if c.ctype == xlrd.XL_CELL_DATE
                        else c.value
                        for c in ws.row(i)
                    ]

            yield book.sheet_names(), cells()
        finally:
            book.release_resources()
    elif name.lower().endswith(".csv"):
        data = raw.decode(
            "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
        )
        try:
            dialect = csv.Sniffer().sniff(data[:4096], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        yield ["CSV"], csv.reader(io.StringIO(data, newline=""), dialect, strict=True)
    else:
        raise ValueError("Choose a CSV, XLS or XLSX file.")


def parse(raw, name, sheet, header, mapping):
    with workbook(raw, name, sheet) as (sheets, rows):
        for _ in range(header - 1):
            next(rows)
        headers = list(map(clean, next(rows)))
        if not headers or len(headers) > 300:
            raise ValueError("Select the header row (up to 300 columns).")
        if mapping is None:
            keys = [norm(h) for h in headers]
            suggested = {}
            for key, aliases in FIELDS.items():
                for alias in (key + "|" + aliases).split("|"):
                    if norm(alias) in keys:
                        suggested[key] = keys.index(norm(alias))
                        break
            sample = next(rows, [])
            return dict(
                headers=headers,
                sheets=sheets,
                suggested=suggested,
                sample=[clean(v)[:80] for v in sample],
            )
        if (
            not isinstance(mapping, dict)
            or "awb" not in mapping
            or len(mapping) < 2
            or any(
                k not in FIELDS or type(i) != int or not 0 <= i < len(headers)
                for k, i in mapping.items()
            )
            or len(set(mapping.values())) != len(mapping)
        ):
            raise ValueError(
                "Map separate columns for AWB and at least one other field."
            )
        result = []
        for i, vals in enumerate(rows, header + 1):
            if i > header + 10000:
                raise ValueError("Split into batches of up to 10,000 rows.")
            if not any(clean(v) for v in vals):
                continue
            try:
                if len(vals) > len(headers) and any(
                    clean(v) for v in vals[len(headers) :]
                ):
                    raise ValueError("too many columns")
                result.append(
                    normalize({k: vals[j] for k, j in mapping.items() if j < len(vals)})
                )
            except ValueError as err:
                raise ValueError(f"Row {i} — {err}") from err
        if not result:
            raise ValueError("No shipment rows found.")
        return result


def save(db, user, name, source, raw, mapping, rows):
    digest = hashlib.sha256(
        source.encode() + json.dumps(mapping, sort_keys=True).encode() + raw
    ).hexdigest()
    try:
        bid = db.execute(
            insert(batches).values(
                digest=digest,
                source=source,
                filename=name,
                uploaded=datetime.now(IST).isoformat()[:19],
                author=user.username,
                count=len(rows),
                active=True,
                original=raw,
                mapping=mapping,
            )
        ).inserted_primary_key[0]
        for chunk in range(0, len(rows), 300):
            db.execute(
                insert(entries),
                [dict(batch=bid, fields=r) for r in rows[chunk : chunk + 300]],
            )
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.scalar(select(batches.c.id).where(batches.c.digest == digest)):
            raise HTTPException(
                409,
                "Already saved. Check the import history, including excluded batches.",
            )
        raise
    return dict(id=bid, count=len(rows), distinct=len({r["awb"] for r in rows}))


parser_lock = threading.Lock()


def process(raw, name, source, sheet, header, columns, user, db):
    if not parser_lock.acquire(blocking=False):
        raise HTTPException(409, "Another import is running. Retry shortly.")
    try:
        try:
            mapping = json.loads(columns) if columns else None
            result = parse(raw, name, sheet, header, mapping)
        except (ValueError, csv.Error) as err:
            raise HTTPException(422, str(err)[:240] or "Check the file format.")
        except Exception:
            raise HTTPException(
                422,
                "Cannot read this sheet. Check the header row or save as UTF-8 CSV.",
            )
        if mapping is None:
            return result
        return save(
            db,
            user,
            name,
            source,
            raw,
            dict(sheet=sheet, header=header, columns=mapping),
            result,
        )
    finally:
        parser_lock.release()


@router.post("/file")
async def upload(
    request: Request,
    name: str = Query(max_length=240),
    source: str = Query(),
    sheet: int = Query(0, ge=0, le=150),
    header: int = Query(1, ge=1, le=100),
    columns: str = Query("", max_length=1200),
    user=Depends(admin),
    db=Depends(storage),
):
    if source not in PLATFORMS:
        raise HTTPException(422, "Select a platform.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > LIMIT:
            raise HTTPException(413, "Split files larger than 6 MB.")
        raw.extend(chunk)
    return await run_in_threadpool(
        process, bytes(raw), name, source, sheet, header, columns, user, db
    )


@router.post("/entry")
def manual(body: dict, source: str, user=Depends(admin), db=Depends(storage)):
    if source not in PLATFORMS or not all(
        isinstance(v, (str, int, float, bool)) and k in FIELDS for k, v in body.items()
    ):
        raise HTTPException(422, "Check the platform and fields.")
    try:
        row = normalize(body)
    except ValueError as err:
        raise HTTPException(422, str(err))
    return save(
        db,
        user,
        "Manual entry.json",
        source,
        json.dumps(body, sort_keys=True).encode(),
        {},
        [row],
    )


@router.get("/batches")
def history(db=Depends(storage)):
    cols = [c for c in batches.c if c.name not in ("original", "digest", "mapping")]
    return [
        dict(r)
        for r in db.execute(select(*cols).order_by(batches.c.id.desc())).mappings()
    ]


@router.get("/batches/{bid}")
def original(bid: int, user=Depends(admin), db=Depends(storage)):
    data = db.scalar(select(batches.c.original).where(batches.c.id == bid))
    if data is None:
        raise HTTPException(404, "Import not found.")
    return Response(
        data,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": "attachment",
        },
    )


@router.put("/batches/{bid}")
def include(bid: int, active: bool, user=Depends(admin), db=Depends(storage)):
    if not db.execute(
        update(batches).where(batches.c.id == bid).values(active=active)
    ).rowcount:
        raise HTTPException(404, "Import not found.")
    db.commit()
    return {"active": active}


@router.get("/entries")
def updates(after: int = 0, db=Depends(storage)):
    q = (
        select(entries.c.id, entries.c.batch, entries.c.fields)
        .join(batches, batches.c.id == entries.c.batch)
        .where(entries.c.id > after, batches.c.active.is_(True))
        .order_by(entries.c.id)
        .limit(1000)
    )
    return [dict(row) for row in db.execute(q).mappings()]


def platform(value):
    raw = norm(value)
    if not raw or raw.startswith("shiprocket"):
        return "Shiprocket"
    if "shadowfax" in raw:
        return "Shadowfax"
    if "delhivery" in raw:
        return "Delhivery"
    return clean(value).title()


def iso(t):
    if not t:
        return None
    if isinstance(t, datetime) and not t.tzinfo:
        t = t.replace(tzinfo=timezone.utc)
    return stamp(t)


@router.get("/os")
def snapshots(after: str = "", db=Depends(storage)):
    # Fetch narrow columns, never raw carrier responses or customer addresses.
    q = (
        select(
            S.order_id,
            O.order_number,
            S.awb,
            S.provider,
            S.courier_name,
            S.courier_service,
            S.selected_courier_name,
            S.booked_at,
            S.latest_tracking_at,
            S.normalized_status,
            S.latest_status,
            S.terminal_status,
            S.delivered_at,
            S.expected_delivery_date,
            S.booking_freight,
            S.ndr_reason,
            S.ndr_attempt,
            S.dispatch_status,
            S.booking_status,
            O.payment_type,
        )
        .outerjoin(O, O.order_id == S.order_id)
        .where(S.order_id > after, S.awb.is_not(None), S.awb != "")
        .order_by(S.order_id)
        .limit(750)
    )
    rows = db.execute(q).all()
    if not rows:
        return []
    awbs = [r.awb for r in rows]
    event_time = func.coalesce(E.provider_event_at, E.recorded_at)
    events = {
        (r.awb, platform(r.provider)): r
        for r in db.execute(
            select(
                E.awb,
                E.provider,
                func.min(
                    case((E.normalized_status == "picked_up", E.provider_event_at))
                ).label("pickup"),
                func.min(
                    case((E.normalized_status == "delivered", E.provider_event_at))
                ).label("delivered"),
                func.min(
                    case(
                        (
                            E.normalized_status.in_(["delivery_attempted", "ndr"]),
                            event_time,
                        )
                    )
                ).label("ndr"),
                func.min(event_time).label("first_seen"),
            )
            .where(E.awb.in_(awbs))
            .group_by(E.awb, E.provider)
        )
    }
    cases = {
        (r.awb, platform(r.provider)): r
        for r in db.execute(
            select(
                N.awb,
                N.provider,
                N.failure_reason,
                N.cod_amount,
                N.order_number,
                N.first_ndr_at,
            )
            .where(N.awb.in_(awbs))
            .order_by(N.first_ndr_at)
        )
    }
    out = []
    for r in rows:
        source = platform(r.provider)
        key = (r.awb, source)
        n = cases.get(key)
        e = events.get(key)
        try:
            due = stamp(r.expected_delivery_date) if r.expected_delivery_date else None
        except ValueError:
            due = None
        current = r.terminal_status or r.normalized_status
        if norm(current) in ("", "unknown", "active", "nonterminal"):
            current = r.latest_status or r.dispatch_status or r.booking_status
        out.append(
            dict(
                osid=r.order_id,
                order=r.order_number or (n and n.order_number) or r.order_id,
                awb=r.awb.strip().upper(),
                source=source,
                partner=r.courier_name or r.selected_courier_name or r.courier_service,
                booked=iso(r.booked_at or (e and e.first_seen)),
                pickup=iso(e and e.pickup),
                delivered=iso(r.delivered_at or (e and e.delivered)),
                due=due,
                status=current,
                asof=iso(r.latest_tracking_at),
                quote=r.booking_freight,
                payment=r.payment_type,
                ndr_at=iso(n.first_ndr_at if n else (e and e.ndr)),
                ndr=bool(n or r.ndr_attempt or r.ndr_reason or (e and e.ndr)),
                reason=(n and n.failure_reason) or r.ndr_reason,
                cod=n.cod_amount if n and n.cod_amount > 0 else None,
            )
        )
    return out


@router.get("/events")
def timeline(awb: str, source: str, db=Depends(storage)):
    q = (
        select(
            E.normalized_status,
            E.provider_event_at,
            E.recorded_at,
            E.location,
            E.reason,
            E.provider,
        )
        .where(func.upper(E.awb) == awb.upper())
        .order_by(E.recorded_at)
    )
    return [
        dict(
            status=r.normalized_status,
            at=iso(r.provider_event_at or r.recorded_at),
            detail=" · ".join(filter(None, [r.location, r.reason])),
        )
        for r in db.execute(q)
        if platform(r.provider) == source
    ]


@router.get("/actions")
def actions(db=Depends(storage)):
    return [
        dict(
            id=r.id,
            awb=r.awb,
            courier=r.courier,
            issue_type=r.issue_type,
            status=r.status,
            notes=r.notes,
            date_raised=r.date_raised,
            closure_date=r.closure_date,
            raised_by=r.raised_by,
        )
        for r in db.scalars(
            select(CourierIssue).order_by(
                CourierIssue.date_raised.desc(), CourierIssue.id.desc()
            )
        )
    ]
