"""Read-only recovery snapshots. Never persist the workbook or contact details."""
from datetime import date, datetime
from io import BytesIO
import json
import logging
import math
import os
import re
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from openpyxl import load_workbook
from starlette.concurrency import run_in_threadpool

from app.core.config import settings


def operator(request: Request):
    user = getattr(request.state, "auth_user", None)
    if getattr(user, "role", None) not in {"owner", "admin", "operator"}:
        raise HTTPException(403, "Sign in to access checkout reports.")
    return user


router = APIRouter(prefix="/checkout-recovery", dependencies=[Depends(operator)])
STORE = settings.data_dir / "checkout_recovery"


def read_seed():
    try:
        value = json.loads(os.getenv("CHECKOUT_REPORTS_V1") or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def number(value):
    n = float(value)
    if not math.isfinite(n) or n < 0 or n > 1e10:
        raise ValueError
    return n


def parse_report(raw: bytes):
    with ZipFile(BytesIO(raw)) as archive:
        files = archive.infolist()
        if len(files) > 150 or sum(f.file_size for f in files) > 12_000_000:
            raise ValueError
    book = load_workbook(BytesIO(raw), read_only=True, data_only=True, keep_links=False)
    try:
        sheet = book["Daily Summary"]
        cells = list(sheet.iter_rows(max_row=18, max_col=11, values_only=True))
        if cells[4][0] != "PAYMENT ATTEMPTS" or cells[4][6] != "CUSTOMERS TO CONTACT":
            raise ValueError
        day = date.fromisoformat(str(cells[2][0]).split("|")[0].strip()).isoformat()
        attempts, contacts, amount = (number(cells[5][i]) for i in (0, 6, 9))
        breakdown = [number(cells[i][3]) for i in range(9, 14)]
        if sum(breakdown) != attempts or contacts > attempts:
            raise ValueError
        rows = []
        follow = book["Customer Follow-up"]
        for row in follow.iter_rows(min_row=4, max_row=5000, max_col=12, values_only=True):
            if not row[0] or row[11] != "No matching order - candidate":
                continue
            phone = re.sub(r"\D", "", str(row[3] or ""))
            stamp = row[1].strftime("%H:%M") if isinstance(row[1], datetime) else "—"
            rows.append([stamp, phone[-4:] if len(phone) >= 10 else "—", number(row[7]),
                         number(row[8]), str(row[9] or "")[:24]])
        if len(rows) != contacts or abs(sum(r[2] for r in rows) - amount) > .01:
            raise ValueError
        return {"day":day, "attempts":attempts, "contacts":contacts, "amount":amount,
                "breakdown":breakdown, "holds":number(cells[12][10]), "rows":rows}
    finally:
        book.close()


def reports():
    seed = read_seed()
    data = {item["day"]:item for item in seed.get("days", [])}
    for path in sorted(STORE.glob("????-??-??.json"), reverse=True)[:90]:
        data[path.stem] = json.loads(path.read_text())
    return {"tracker":seed.get("tracker"), "days":[data[k] for k in sorted(data, reverse=True)[:90]]}


@router.get("")
def get_reports(response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return reports()


def save_report(raw):
    try:
        item = parse_report(raw)
    except Exception:
        raise HTTPException(422, "Use the original Mumchies recovery XLSX with matching summary and candidate totals.") from None
    STORE.mkdir(parents=True, exist_ok=True)
    dest = STORE / (item["day"] + ".json")
    for previous in reports()["days"]:
        if previous["day"] == item["day"]:
            if previous["rows"] != item["rows"] or previous["breakdown"] != item["breakdown"] or previous["holds"] != item["holds"]:
                raise HTTPException(409, "This date already has a different report. The original was preserved.")
            return {"day":item["day"], "duplicate":True}
    with NamedTemporaryFile(dir=STORE, mode="w", delete=False) as file:
        json.dump(item, file)
    try:
        os.link(file.name, dest)
    except FileExistsError:
        raise HTTPException(409, "Report added in another session. Refresh the panel.") from None
    finally:
        os.unlink(file.name)
    return {"day":item["day"], "duplicate":False}


@router.post("")
async def import_report(request: Request, user=Depends(operator)):
    if user.role not in {"admin", "owner"}:
        raise HTTPException(403, "Only admins and owners can import reports.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 3_000_000:
            raise HTTPException(413, "Maximum report size is 3 MB.")
        raw.extend(chunk)
    return await run_in_threadpool(save_report, bytes(raw))


@router.on_event("startup")
def check_recovery_source():
    logging.getLogger("uvicorn.error").info(
        "checkout_recovery seed_reports=%d tracker_configured=%s",
        len(read_seed().get("days", [])), bool(read_seed().get("tracker")),
    )
