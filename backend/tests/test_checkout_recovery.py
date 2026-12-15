from io import BytesIO
from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest
from app.api.routes import recovery


def report(value=120, verification="No matching order - candidate"):
    book = Workbook()
    summary = book.active
    summary.title = "Daily Summary"
    for key, v in {"A3":"2026-12-14 | PayU", "A5":"PAYMENT ATTEMPTS", "G5":"CUSTOMERS TO CONTACT",
                   "A6":2,"G6":1,"J6":value,"D10":1,"D11":1,"D12":0,"D13":0,"D14":0,"K13":0}.items():
        summary[key] = v
    sheet = book.create_sheet("Customer Follow-up")
    for key,v in {"A4":"id","D4":"9999901234","H4":120,"I4":1,"J4":"dropped","L4":verification}.items():
        sheet[key]=v
    out = BytesIO()
    book.save(out)
    return out.getvalue()


@pytest.mark.parametrize("args", [{"value":500},{"verification":"Manual review"}])
def test_reject_inconsistent_reports(args):
    with pytest.raises(ValueError):
        recovery.parse_report(report(**args))


def test_import_and_roles(tmp_path,monkeypatch):
    monkeypatch.setattr(recovery,"STORE",tmp_path)
    monkeypatch.delenv("CHECKOUT_REPORTS_V1",raising=False)
    app=FastAPI()
    app.include_router(recovery.router)
    client=TestClient(app)
    route="/checkout-recovery"
    assert client.get(route).status_code==403
    app.dependency_overrides[recovery.operator]=lambda:SimpleNamespace(role="operator")
    assert client.post(route,content=report()).status_code==403
    app.dependency_overrides[recovery.operator]=lambda:SimpleNamespace(role="owner")
    assert client.post(route,content=b"not excel").status_code==422
    assert not client.post(route,content=report()).json()["duplicate"]
    assert client.post(route,content=report()).json()["duplicate"]
    result=client.get(route)
    assert len(result.json()["days"])==1
    assert "9999901234" not in result.text
    assert "1234" in result.text
    assert "no-store" in result.headers["cache-control"]
