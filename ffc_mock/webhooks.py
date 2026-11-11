"""Outbound webhooks: the mock acting as FFC, pushing events to your app.

Payloads are flat JSON: no event name, no order lines and no status code (only
status_id and status_key). Order events carry the order header, Inventory
Transfer Received the transfer header, Inventory Transfer Complete one transfer
line, Rework Completed the rework. Product and Rework Created are guesses.
"""
import copy
import hashlib
import hmac
import json
import time
import uuid
from typing import Any, Optional
from urllib.parse import quote

import httpx

from .config import settings
from .state import (
    SAMPLE_TRANSFER, change_tag, make_transfer_lines, now_iso, state, status_fields, today_iso,
)

# event slug -> (group, action). Default path: /fulfillment/<group>/<action>.
EVENTS: dict[str, tuple[str, str]] = {
    "inventory-transfer-awaiting-booking-confirmation": ("stock", "awaiting_booking_confirmation"),
    "inventory-transfer-complete": ("stock", "complete"),
    "inventory-transfer-created": ("stock", "created"),
    "inventory-transfer-expected": ("stock", "expected"),
    "inventory-transfer-not-received": ("stock", "not_received"),
    "inventory-transfer-received": ("stock", "received"),
    "order-accepted": ("order", "accepted"),
    "order-cancelled": ("order", "cancelled"),
    "order-created": ("order", "created"),
    "order-dispatched": ("order", "dispatched"),
    "order-held": ("order", "held"),
    "product-created": ("product", "created"),
    "product-deleted": ("product", "deleted"),
    "rework-completed": ("rework", "completed"),
    "rework-created": ("rework", "created"),
}

# The status an event leaves the order or transfer in (FFC's codes, /api/statuses).
ORDER_EVENT_STATUS = {
    "created": "SO-DFT", "accepted": "SO-OP", "held": "SO-HO", "dispatched": "SO-D", "cancelled": "SO-C",
}
TRANSFER_EVENT_STATUS = {
    "created": "IT-D", "expected": "IT-TE", "awaiting_booking_confirmation": "IT-ATRC",
    "received": "IT-TR", "complete": "IT-C", "not_received": "IT-INR",
}


def default_path(event: str) -> str:
    group, action = EVENTS[event]
    return f"/fulfillment/{group}/{action}"


def make_client() -> httpx.AsyncClient:  # patched in tests
    return httpx.AsyncClient(timeout=settings.webhook_timeout)


def _transfer(transfer_id: Optional[int]) -> tuple[int, dict]:
    """The transfer the event is about, registered with lines if new, since the receiver may call back for them."""
    tid = transfer_id or SAMPLE_TRANSFER["id"]
    if tid not in state.transfers:
        state.transfers[tid] = {
            "header": {**copy.deepcopy(SAMPLE_TRANSFER), "id": tid},
            "lines": make_transfer_lines(tid, state.products),
        }
    return tid, state.transfers[tid]


def _transfer_payload(action: str, transfer_id: Optional[int], overrides: dict) -> dict[str, Any]:
    tid, transfer = _transfer(transfer_id or overrides.get("id"))
    # status_key is confirmed only for "received"; the others are a guess.
    transfer["header"].update(status_fields(TRANSFER_EVENT_STATUS[action], f"{action}_inventory_transfers"))
    if action == "complete":
        # One event per transfer line.
        line = transfer["lines"][0]
        payload = {
            "id": line["id"],
            "actual_receipt_date": now_iso() + ".000",
            "change_tag": change_tag(),
            "inventory_transfer_id": tid,
            "line_value": 0.0,
            "price": 0.0,
            "product_code": line["product_code"],
            "product_description": line["product_description"],
            "product_id": line["product_id"],
            "quantity": line["quantity"],
            "sort_order": line["sort_order"],
        }
    else:
        payload = copy.deepcopy(transfer["header"])
        if action == "received":
            payload.setdefault("date_arrived", now_iso())
    payload.update(overrides)
    if action != "complete":
        transfer["header"].update(overrides)
    return payload


def _order_payload(action: str, order_id: Optional[int], overrides: dict, sync_state: bool,
                   status_code: Optional[str]) -> dict[str, Any]:
    imported_reference = overrides.get("imported_reference")
    order = state.find_order(order_id or overrides.get("id"), None if order_id else imported_reference)
    if order is None:
        # No submitted order to refer to: fabricate a stub so callbacks resolve.
        order = state.create_order(
            {"reference": imported_reference,
             "order_lines": [{"product_code": c, "quantity": 1} for c in state.products]},
            order_id=order_id or overrides.get("id"),
        )
    code = status_code or ORDER_EVENT_STATUS[action]
    target = order if sync_state else copy.deepcopy(order)
    if action == "dispatched":
        state.dispatch_order(target, code)
    else:
        state.set_order_status(target, code)
    return {**copy.deepcopy(target["header"]), **overrides}


def _rework_payload(action: str, overrides: dict) -> dict[str, Any]:
    """The rework points at the inventory transfer it was about."""
    status = status_fields("RW-C" if action == "completed" else "RW-D", f"rework_{action}")
    transfer = _transfer(None)[1]["header"]
    payload = {
        "id": 400001, "reference": "1000-50000002", "store_id": transfer["store_id"],
        "date_created": now_iso(), "transaction_date": today_iso(),
        "status_key": status["status_key"], "status_id": status["status_id"],
        "description_of_rework": transfer["reference"], "estimate": 10.0,
    }
    return {**payload, **overrides}


def build_payload(event: str, order_id: Optional[int], transfer_id: Optional[int],
                  overrides: dict, sync_state: bool, status_code: Optional[str] = None) -> dict[str, Any]:
    group, action = EVENTS[event]
    if group == "stock":
        return _transfer_payload(action, transfer_id, overrides)
    if group == "order":
        return _order_payload(action, order_id, overrides, sync_state, status_code)
    if group == "rework":
        return _rework_payload(action, overrides)
    # Product events: shape unknown (never seen).
    return {"id": overrides.get("id", 1001), "date_created": now_iso(), **overrides}


def signature(body: bytes) -> str:
    """Signature-HMAC256: HMAC-SHA256 of the raw body,
    keyed with the webhook subscription's secret (here WEBHOOK_SIGNING_KEY), in
    uppercase hex without each byte's leading zero (0x0A is "A", not "0A")."""
    digest = hmac.new(settings.webhook_signing_key.encode(), body, hashlib.sha256).digest()
    return "".join(f"{byte:X}" for byte in digest)


def _url(base_url: Optional[str], path: str) -> str:
    url = (base_url or settings.webhook_base_url).rstrip("/") + path
    if settings.webhook_token and "token=" not in path:
        url += ("&" if "?" in url else "?") + "token=" + quote(settings.webhook_token)
    return url


async def send(*, method: str, base_url: Optional[str], path: str, json_body: Any = None,
               raw_body: Optional[str] = None, headers: Optional[dict] = None, repeat: int = 1) -> list[dict]:
    url = _url(base_url, path)
    if raw_body is not None:
        content = raw_body.encode()
    elif method.upper() != "GET":
        content = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode()
    else:
        content = b""
    hdrs = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "ffc-mock-server",
        "Signature-Hmac256": signature(content),
        **(headers or {}),
    }
    results = []
    async with make_client() as client:
        for _ in range(max(1, repeat)):
            started = time.perf_counter()
            resp = await client.request(method.upper(), url, content=content or None,
                                        headers={**hdrs, "Request-Id": f"|{uuid.uuid4().hex}."})
            try:
                body: Any = resp.json()
            except Exception:
                body = resp.text
            results.append({
                "sent_to": url, "status_code": resp.status_code, "response_body": body,
                "elapsed_ms": round((time.perf_counter() - started) * 1000),
            })
    return results
