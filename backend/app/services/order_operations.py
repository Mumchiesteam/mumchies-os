"""Local persistent operational storage for orders."""

from __future__ import annotations

import json
import os
import tempfile
import logging
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from app.core.config import settings
from app.services.runtime_metrics import rss_mb

OPS_FILE = settings.data_dir / "order_operations.json"
OPS_FILE.parent.mkdir(parents=True, exist_ok=True)
LOGGER = logging.getLogger(__name__)
PREVIOUS_PENDING_CALL_RESULTS = {"No Answer", "Busy", "Switched Off", "Callback Requested", "On Hold"}


class _TimedLock:
    """Keep the file store serialized while exposing production lock contention."""

    def __init__(self) -> None:
        self._lock = Lock()

    def __enter__(self) -> "_TimedLock":
        started = time.perf_counter()
        self._lock.acquire()
        LOGGER.info("order_operations_lock wait_ms=%.2f", (time.perf_counter() - started) * 1000)
        return self

    def __exit__(self, *_args: object) -> None:
        self._lock.release()


class _StoredRow(bytes):
    """Already serialized by the atomic writer, never supplied by callers."""


class _OrderEdit(dict):
    """One changed order plus an immutable source index under the store lock."""

    def items(self):
        identity, offsets = self.source
        with OPS_FILE.open("rb") as src:
            if OrderOperationsStore._identity(os.fstat(src.fileno())) != identity:
                raise OSError("Operations file changed during edit")
            for key, (start, size) in offsets.items():
                if key in self:
                    yield key, self[key]
                else:
                    src.seek(start)
                    raw = src.read(size)
                    if len(raw) != size:
                        raise OSError("Short operations read")
                    yield key, _StoredRow(raw)
        for key, value in super().items():
            if key not in offsets:
                yield key, value


class OrderOperationsStore:
    @classmethod
    def _edit(cls, order_id):
        if cls._index is None or not isinstance(order_id, str) or not OPS_FILE.exists():
            return cls._read_all()
        identity, offsets = cls._index
        with OPS_FILE.open("rb") as src:
            if cls._identity(os.fstat(src.fileno())) != identity:
                cls._index = None
                return cls._read_all()
            edit = _OrderEdit()
            edit.source = cls._index
            if order_id in offsets:
                start, size = offsets[order_id]
                src.seek(start)
                edit[order_id] = json.loads(src.read(size))
            return edit

    _lock = _TimedLock()
    _default_record = {
        "call_logs": [],
        "address_confirmation_comments": [],
        "cancellation": None,
        "timeline_events": [],
        "corrected_address": None,
        "package_details": None,
        "package_revision": 0,
        "package_provenance": None,
        "selected_courier": None,
        "address_verified": False,
        "address_verified_at": None,
        "address_verified_by": None,
        "verified_address_snapshot": None,
        "address_revision": 0,
        "address_provenance": None,
        "courier_sync_status": None,
        "courier_sync_error": None,
        "address_sync_results": {
            "shopify_order": "not_applicable",
            "shopify_customer": "not_applicable",
            "shiprocket": "not_applicable",
            "delhivery": "not_applicable",
        },
        "human_actions": [],
        "first_action_at": None,
        "previous_pending_entered_at": None,
        "shadowfax_direct_test": None,
    }

    @classmethod
    def _read_all(cls) -> dict[str, Any]:
        started = time.perf_counter()
        if not OPS_FILE.exists():
            LOGGER.info("order_operations_read duration_ms=%.2f records=0", (time.perf_counter() - started) * 1000)
            return {}
        with OPS_FILE.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        LOGGER.info("order_operations_read duration_ms=%.2f records=%d file_bytes=%d rss_mb=%s", (time.perf_counter() - started) * 1000, len(payload), OPS_FILE.stat().st_size, rss_mb())
        return payload

    @classmethod
    def _write_all(cls, payload: dict[str, Any]) -> None:
        started = time.perf_counter()
        # Keep a compact JSON object compatible with existing readers. Only
        # encode one record at a time, indexing byte ranges under the store lock.
        offsets = {}
        with tempfile.NamedTemporaryFile(dir=OPS_FILE.parent, mode="wb", buffering=131072, delete=False) as handle:
            try:
                handle.write(b"{")
                for index, (key, value) in enumerate(payload.items()):
                    if not isinstance(key, str):
                        # Match the JSON encoder's numeric order ID conversion.
                        key = json.dumps(key, allow_nan=False) if isinstance(key, (int, float)) or key is None else key
                        if not isinstance(key, str):
                            raise TypeError("Invalid order ID")
                    if index:
                        handle.write(b",")
                    handle.write(json.dumps(key, ensure_ascii=False).encode("utf-8"))
                    handle.write(b":")
                    row = value if isinstance(value, _StoredRow) else json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    offsets[key] = (handle.tell(), len(row))
                    handle.write(row)
                handle.write(b"}")
                handle.flush()
                identity = cls._identity(os.fstat(handle.fileno()))
                handle.close()
                os.replace(handle.name, OPS_FILE)
                cls._index = (identity, offsets)
            finally:
                Path(handle.name).unlink(missing_ok=True)
        LOGGER.info("order_operations_write duration_ms=%.2f records=%d file_bytes=%d rss_mb=%s", (time.perf_counter() - started) * 1000, len(offsets), OPS_FILE.stat().st_size, rss_mb())

    # Never persist a separate index. After restart or external replacement,
    # use the original full reader until the next successful atomic write.
    _index = None

    @staticmethod
    def _identity(stat: os.stat_result) -> tuple[int, ...]:
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    @classmethod
    def get(cls, order_id: str) -> dict[str, Any]:
        with cls._lock:
            if cls._index is not None and OPS_FILE.exists():
                identity, offsets = cls._index
                with OPS_FILE.open("rb") as handle:
                    if cls._identity(os.fstat(handle.fileno())) == identity:
                        location = offsets.get(order_id)
                        if location is None:
                            return deepcopy(cls._default_record)
                        start, size = location
                        handle.seek(start)
                        return json.loads(handle.read(size))
                cls._index = None
            return cls._read_all().get(order_id, deepcopy(cls._default_record))

    @staticmethod
    def _record_action(record: dict[str, Any], action: str, timestamp: str | None = None, operator: str | None = None) -> None:
        occurred_at = timestamp or datetime.now(timezone.utc).isoformat()
        record.setdefault("human_actions", []).append({"action": action, "timestamp": occurred_at, "operator": operator})
        record["first_action_at"] = record.get("first_action_at") or occurred_at

    @classmethod
    def all(cls) -> dict[str, dict[str, Any]]:
        with cls._lock:
            return cls._read_all()

    @classmethod
    def update_shadowfax_direct_test(cls, order_id: str, **fields: Any) -> dict[str, Any]:
        """Persist sanitized diagnostics for the temporary order-324541 test."""
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            state = record.get("shadowfax_direct_test") or {}
            state.update(fields)
            record["shadowfax_direct_test"] = state
            data[order_id] = record
            cls._write_all(data)
            return deepcopy(state)

    @classmethod
    def reset_legacy_shadowfax_direct_test(cls, order_id: str) -> None:
        """Remove only the temporary legacy guard/diagnostics for order 324541."""
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            record["timeline_events"] = [
                event for event in record.get("timeline_events", [])
                if event.get("action") != "shadowfax_direct_test_324541_started"
            ]
            record["shadowfax_direct_test"] = None
            data[order_id] = record
            cls._write_all(data)

    @classmethod
    def save_address(cls, order_id: str, address: dict[str, Any], courier_sync_status: str | None = None, courier_sync_error: str | None = None, operator: str | None = None) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            record["corrected_address"] = address
            record["selected_courier"] = record.get("selected_courier")
            record["address_verified"] = False
            record["address_verified_at"] = None
            record["address_verified_by"] = None
            record["verified_address_snapshot"] = None
            record["courier_sync_status"] = courier_sync_status
            record["courier_sync_error"] = courier_sync_error
            cls._record_action(record, "address_corrected", operator=operator)
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def save_verified_address_if_current(
        cls, order_id: str, address: dict[str, Any], *, expected_revision: int,
        visible_order_number: str, operator: str, verified: bool,
        address_sync_results: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically save a same-order address; stale writers never modify the record."""
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            current_revision = int(record.get("address_revision") or 0)
            if expected_revision != current_revision:
                raise ValueError(f"stale_address_revision:{current_revision}")
            occurred_at = datetime.now(timezone.utc).isoformat()
            revision = current_revision + 1
            provenance = {
                "order_id": order_id, "order_number": visible_order_number,
                "source": "operator_corrected", "saved_at": occurred_at,
                "verified_at": occurred_at if verified else None,
                "operator": operator, "revision": revision,
            }
            record.update({
                "corrected_address": deepcopy(address),
                "address_verified": verified,
                "address_verified_at": occurred_at if verified else None,
                "address_verified_by": operator if verified else None,
                "verified_address_snapshot": deepcopy(address) if verified else None,
                "address_revision": revision,
                "address_provenance": provenance,
                "courier_sync_status": None,
                "courier_sync_error": None,
            })
            if address_sync_results is not None:
                record["address_sync_results"] = deepcopy(address_sync_results)
            cls._record_action(record, "address_verified" if verified else "address_corrected", occurred_at, operator)
            record.setdefault("timeline_events", []).append({
                "action": "address_verified" if verified else "address_corrected",
                "timestamp": occurred_at, "operator": operator,
                "details": {"order_id": order_id, "revision": revision},
            })
            data[order_id] = record
            cls._write_all(data)
            return deepcopy(record)

    @classmethod
    def append_address_confirmation(cls, order_id: str, comment: str, operator: str, timestamp: str) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            entry = {"comment": comment, "operator": operator, "timestamp": timestamp}
            record["address_confirmation_comments"] = [entry, *record.get("address_confirmation_comments", [])]
            cls._record_action(record, "address_confirmation_commented", timestamp, operator)
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def record_timeline_event(cls, order_id: str, action: str, *, operator: str | None = None, details: dict[str, Any] | None = None, timestamp: str | None = None) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            occurred_at = timestamp or datetime.now(timezone.utc).isoformat()
            record.setdefault("timeline_events", []).append({"action": action, "timestamp": occurred_at, "operator": operator, "details": details or {}})
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def save_cancellation(cls, order_id: str, result: dict[str, Any], operator: str, timestamp: str) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            record["cancellation"] = {**result, "operator": operator, "timestamp": timestamp}
            confirmed = str((result.get("shiprocket") or {}).get("status") or "").casefold() in {"confirmed", "already_cancelled"}
            if confirmed:
                record["call_logs"] = [{"result": "Cancelled", "comment": result.get("comment") or "", "operator": operator, "timestamp": timestamp}, *record.get("call_logs", [])]
                cls._record_action(record, "order_cancelled", timestamp, operator)
                action = "order_cancelled"
            else:
                cls._record_action(record, "cancellation_requested", timestamp, operator)
                action = "cancellation_requested"
            record.setdefault("timeline_events", []).append({"action": action, "timestamp": timestamp, "operator": operator, "details": result})
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def append_call_log(cls, order_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            prior_logs = record.get("call_logs", [])
            prior_result = str(prior_logs[0].get("result") or "") if prior_logs and isinstance(prior_logs[0], dict) else ""
            next_result = str(entry.get("result") or "")
            if next_result in PREVIOUS_PENDING_CALL_RESULTS and prior_result not in PREVIOUS_PENDING_CALL_RESULTS:
                record["previous_pending_entered_at"] = entry.get("timestamp") or datetime.now(timezone.utc).isoformat()
            record["call_logs"] = [entry, *record.get("call_logs", [])]
            cls._record_action(record, "call_logged", entry.get("timestamp"), entry.get("operator"))
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def verify_address(cls, order_id: str, operator: str, snapshot: dict[str, Any], verified_at: str) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            record["address_verified"] = True
            record["address_verified_at"] = verified_at
            record["address_verified_by"] = operator
            record["verified_address_snapshot"] = snapshot
            cls._record_action(record, "address_verified", verified_at, operator)
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def save_package_details(cls, order_id: str, package_details: dict[str, Any]) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            record["package_details"] = package_details
            cls._record_action(record, "package_details_saved")
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def save_package_details_with_timeline(cls, order_id: str, package_details: dict[str, Any], operator: str) -> dict[str, Any]:
        """Persist package state and its audit entry in one locked file write."""
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            occurred_at = datetime.now(timezone.utc).isoformat()
            revision = int(record.get("package_revision") or 0) + 1
            record["package_details"] = package_details
            record["package_revision"] = revision
            record["package_provenance"] = {"order_id": order_id, "saved_at": occurred_at, "operator": operator, "revision": revision}
            cls._record_action(record, "package_details_saved", occurred_at, operator)
            record.setdefault("timeline_events", []).append({
                "action": "package_details_updated", "timestamp": occurred_at,
                "operator": operator, "details": {},
            })
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def prepare_courier_lookup(cls, order_id: str, package_details: dict[str, Any], operator: str) -> dict[str, Any]:
        """Persist the package and invalidate the prior quote in one locked file write."""
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            occurred_at = datetime.now(timezone.utc).isoformat()
            revision = int(record.get("package_revision") or 0) + 1
            record["package_details"] = package_details
            record["package_revision"] = revision
            record["package_provenance"] = {"order_id": order_id, "saved_at": occurred_at, "operator": operator, "revision": revision}
            cls._record_action(record, "package_details_saved", occurred_at, operator)
            record.setdefault("timeline_events", []).append({
                "action": "package_details_updated", "timestamp": occurred_at,
                "operator": operator, "details": {},
            })
            record["selected_courier"] = None
            cls._record_action(record, "courier_selected")
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def save_selected_courier(cls, order_id: str, selected_courier: dict[str, Any] | None) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            record["selected_courier"] = selected_courier
            cls._record_action(record, "courier_selected")
            data[order_id] = record
            cls._write_all(data)
            return record

    @classmethod
    def save_courier_selection(cls, order_id: str, package_details: dict[str, Any], selected_courier: dict[str, Any], operator: str) -> dict[str, Any]:
        """Persist an explicit package/courier choice atomically in one file write."""
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            occurred_at = datetime.now(timezone.utc).isoformat()
            revision = int(record.get("package_revision") or 0) + 1
            record["package_details"] = package_details
            record["package_revision"] = revision
            record["package_provenance"] = {"order_id": order_id, "saved_at": occurred_at, "operator": operator, "revision": revision}
            cls._record_action(record, "package_details_saved", occurred_at, operator)
            record.setdefault("timeline_events", []).append({"action": "package_details_updated", "timestamp": occurred_at, "operator": operator, "details": {}})
            # Preserve the existing action history while committing the final
            # selection directly, so no transient unselected state is exposed.
            cls._record_action(record, "courier_selected", occurred_at, operator)
            record["selected_courier"] = selected_courier
            cls._record_action(record, "courier_selected", occurred_at, operator)
            record.setdefault("timeline_events", []).append({
                "action": "courier_selected", "timestamp": occurred_at, "operator": operator,
                "details": {"provider": selected_courier.get("provider"), "courier_id": selected_courier.get("courier_id"), "courier_name": selected_courier.get("courier_name")},
            })
            data[order_id] = record
            cls._write_all(data)
            return deepcopy(record)

    @classmethod
    def save_address_sync_results(cls, order_id: str, results: dict[str, Any]) -> dict[str, Any]:
        with cls._lock:
            data = cls._edit(order_id)
            record = data.get(order_id, deepcopy(cls._default_record))
            record["address_sync_results"] = results
            data[order_id] = record
            cls._write_all(data)
            return record
