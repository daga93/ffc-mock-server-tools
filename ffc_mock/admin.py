"""Admin (state/failure/request-log control) and webhook trigger endpoints."""
import secrets
from typing import Any, Literal, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

from . import webhooks
from .config import settings
from .failures import MODES
from .state import STATUS_BY_CODE, state, status_fields

_token_header = APIKeyHeader(name="x-admin-token", auto_error=False)


def require_admin(token: Optional[str] = Security(_token_header)) -> None:
    if settings.admin_token and not secrets.compare_digest(token or "", settings.admin_token):
        raise HTTPException(401, "Missing or invalid x-admin-token")


admin = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
trigger = APIRouter(prefix="/trigger", tags=["trigger"], dependencies=[Depends(require_admin)])


# ---- state -------------------------------------------------------------------

@admin.get("/state")
def get_state():
    return state.snapshot()


@admin.put("/state")
def replace_state(snapshot: dict[str, Any]):
    """Replace the whole state with a snapshot shaped like GET /admin/state."""
    state.load({**state.snapshot(), **snapshot})
    return state.snapshot()


@admin.post("/reset")
def reset():
    state.reset()
    return {"status": "reset"}


class Options(BaseModel):
    stock_at_store_wrapped: Optional[bool] = None
    stock_by_batch_wrapped: Optional[bool] = None


@admin.patch("/options")
def set_options(opts: Options):
    """Toggle {"data": [...]} vs bare-list responses (both styles occur)."""
    state.options.update(opts.model_dump(exclude_none=True))
    return state.options


class StockItem(BaseModel):
    product_id: int
    stock_store_id: int
    available_stock: int
    physical_stock: Optional[int] = None


@admin.put("/stock")
def upsert_stock(items: list[StockItem]):
    """Upsert stock levels by (product_id, stock_store_id). Add a 2nd store to test store filtering."""
    return [state.upsert_stock(i.model_dump(exclude_none=True)) for i in items]


class BatchItem(BaseModel):
    product_id: int
    stock_store_id: int
    batch_reference: str
    free_stock: int
    expiry_date: Optional[str] = None


@admin.put("/batches")
def upsert_batches(items: list[BatchItem]):
    """Upsert batches by (product_id, stock_store_id, batch_reference), e.g. free_stock=0 to test zero-ing."""
    return [state.upsert_batch(i.model_dump(exclude_none=True)) for i in items]


@admin.delete("/products/{product_id}/stock")
def drop_product_stock(product_id: int):
    """Make a product vanish from every stock endpoint ('confirmed missing in FFC')."""
    state.delete_product_stock(product_id)
    return {"status": "deleted", "product_id": product_id}


def _check_status(code: Optional[str]) -> None:
    if code and code not in STATUS_BY_CODE:
        raise HTTPException(400, f"Unknown FFC status code {code!r}; see GET /api/statuses")


class OrderPatch(BaseModel):
    status_code: Optional[str] = Field(None, description="FFC status code, e.g. SO-BO (sets status_id/status_key)")
    packages: Optional[list[dict]] = None
    line_batches: Optional[dict[int, list[dict]]] = Field(
        None, description="order line id -> list of {batch_reference, batch_quantity, expiry_date}")
    line_quantities: Optional[dict[int, int]] = Field(
        None, description="order line id -> quantity_packed, what this order ships (partial dispatch)")


@admin.patch("/orders/{order_id}")
def patch_order(order_id: int, patch: OrderPatch):
    order = state.orders.get(order_id)
    if not order:
        raise HTTPException(404, "Order not found (submit one via POST /api/orders first)")
    _check_status(patch.status_code)
    if patch.status_code:
        state.set_order_status(order, patch.status_code)
    if patch.packages is not None:
        order["packages"] = patch.packages
    for line_id, quantity in (patch.line_quantities or {}).items():
        line = state.line_by_id(line_id)
        if line:
            line["quantity_packed"] = quantity
            order["packed_set"] = True
    for line_id, batches in (patch.line_batches or {}).items():
        line = state.line_by_id(line_id)
        if line:
            line["batches"] = batches
    return order


class PartShip(BaseModel):
    line_quantities: dict[int, int] = Field(
        ..., description="order line id -> quantity FFC ships now, as a new order")


@admin.post("/orders/{order_id}/part_ship")
def part_ship_order(order_id: int, body: PartShip):
    """FFC ships part of an order on back order: the part becomes a new order
    with the same imported_reference, the rest stays on this one (SO-BO).
    Then trigger order-dispatched with the new order's id."""
    order = state.orders.get(order_id)
    if not order:
        raise HTTPException(404, "Order not found")
    return state.part_ship(order, body.line_quantities)


class TransferPut(BaseModel):
    header: dict[str, Any] = {}
    lines: Optional[list[dict]] = None


@admin.put("/transfers/{transfer_id}")
def put_transfer(transfer_id: int, body: TransferPut):
    """Create/update an inventory transfer served by /api/inventory_transfers/{id}[/lines]."""
    from .state import SAMPLE_TRANSFER, make_transfer_lines
    import copy
    t = state.transfers.setdefault(transfer_id, {
        "header": {**copy.deepcopy(SAMPLE_TRANSFER), "id": transfer_id},
        "lines": make_transfer_lines(transfer_id, state.products),
    })
    t["header"].update(body.header)
    if body.lines is not None:
        t["lines"] = body.lines
    return t


# ---- returns -----------------------------------------------------------------

class ReturnLine(BaseModel):
    product_code: str
    quantity: int = 1
    damaged: bool = False
    return_reason_id: int = 1
    return_action: int = 1
    replacement_product_code: Optional[str] = None
    comments: str = ""


class ReturnCreate(BaseModel):
    order_id: Optional[int] = Field(None, description="Mock order returned (default: most recently submitted)")
    lines: Optional[list[ReturnLine]] = Field(None, description="Default: one of each order line")
    status_code: str = Field("RTN-RE", description="FFC status code of the return")


@admin.post("/returns")
def create_return(body: ReturnCreate):
    """A customer return of an order, served by /api/returns[/{id}[/lines]]."""
    _check_status(body.status_code)
    order = state.find_order(body.order_id)
    if not order:
        raise HTTPException(404, "Order not found (submit one via POST /api/orders first)")
    lines = [ln.model_dump() for ln in body.lines] if body.lines else [
        {"product_code": ln["product_code"], "quantity": 1} for ln in order["lines"]]
    return state.create_return(order, lines, body.status_code)


class ReturnPatch(BaseModel):
    status_code: Optional[str] = None
    completed: Optional[bool] = None
    archived: Optional[bool] = None


@admin.patch("/returns/{return_id}")
def patch_return(return_id: int, patch: ReturnPatch):
    ret = state.returns.get(return_id)
    if not ret:
        raise HTTPException(404, "Return not found")
    _check_status(patch.status_code)
    if patch.status_code:
        ret["header"].update(status_fields(patch.status_code, "returns"))
    ret["header"].update(patch.model_dump(exclude_none=True, exclude={"status_code"}))
    return ret


# ---- failure injection ------------------------------------------------------

class FailureRule(BaseModel):
    path: str = Field(description="fnmatch glob on the request path, e.g. /api/products/*/stock_by_batch")
    method: Optional[str] = Field(None, description="GET/POST; omit for any")
    mode: Literal[MODES] = "status"  # type: ignore[valid-type]
    status_code: Optional[int] = None
    body: Optional[Any] = None
    headers: Optional[dict[str, str]] = None
    delay_seconds: Optional[float] = None
    times: Optional[int] = Field(None, description="Fail this many matching requests, then self-remove. Omit = forever")


@admin.get("/failures")
def list_failures():
    return state.failures


@admin.post("/failures")
def add_failure(rule: FailureRule):
    return state.add_failure(rule.model_dump())


@admin.delete("/failures")
def clear_failures():
    state.failures.clear()
    return {"status": "cleared"}


@admin.delete("/failures/{rule_id}")
def delete_failure(rule_id: str):
    before = len(state.failures)
    state.failures[:] = [r for r in state.failures if r["id"] != rule_id]
    if len(state.failures) == before:
        raise HTTPException(404, "No such rule")
    return {"status": "deleted"}


# ---- request log -----------------------------------------------------------

@admin.get("/requests")
def request_log(limit: int = 50):
    """What was actually sent to the mock (newest last), incl. order-submission bodies."""
    return list(state.requests)[-limit:]


@admin.delete("/requests")
def clear_requests():
    state.requests.clear()
    return {"status": "cleared"}


# ---- webhook triggers -------------------------------------------------------

class TriggerRequest(BaseModel):
    overrides: dict[str, Any] = Field(default_factory=dict, description="Merged over the generated payload")
    order_id: Optional[int] = Field(None, description="Order events: which mock order (default: most recently submitted)")
    transfer_id: Optional[int] = Field(None, description="Inventory-transfer events: which transfer (default: the sample transfer)")
    path: Optional[str] = Field(None, description="Override the webhook path, e.g. /fulfillment/stock/whatever")
    base_url: Optional[str] = Field(None, description="Override WEBHOOK_BASE_URL for this call")
    raw_body: Optional[str] = Field(None, description="Send this exact string instead of JSON (malformed-payload tests)")
    headers: dict[str, str] = Field(default_factory=dict)
    repeat: int = Field(1, ge=1, le=20, description="Send N times - FFC retries, so test duplicates")
    sync_state: bool = Field(True, description="Order events: also update the mock order's status/packages to match")
    status_code: Optional[str] = Field(
        None, description="Order events: the FFC status the order ends in, e.g. SO-BO or CO-D "
        "(default by event: SO-DFT, SO-OP, SO-HO, SO-D, SO-C). GET /api/orders/{id} answers it too")


async def _send(**kw):
    try:
        return await webhooks.send(**kw)
    except httpx.TimeoutException as exc:
        raise HTTPException(504, (
            f"{kw['base_url'] or settings.webhook_base_url} did not answer within "
            f"{settings.webhook_timeout:g}s ({type(exc).__name__}). It may still be processing the webhook "
            "(slow handlers happen): check the receiver's logs, or raise WEBHOOK_TIMEOUT."))
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Could not reach {kw['base_url'] or settings.webhook_base_url}: {exc!r}")


@trigger.get("/")
def list_events():
    return {ev: webhooks.default_path(ev) for ev in webhooks.EVENTS}


@trigger.post("/custom/{subpath:path}")
async def trigger_custom(subpath: str, req: TriggerRequest = TriggerRequest(), method: str = "POST"):
    """Hit any /fulfillment/<subpath> (to test how unknown paths are handled)."""
    path = f"/fulfillment/{subpath}"
    body = req.overrides or {"id": 1, "note": "arbitrary mock event"}
    results = await _send(method=method, base_url=req.base_url, path=path, json_body=body,
                          raw_body=req.raw_body, headers=req.headers, repeat=req.repeat)
    return {"payload": body, "results": results}


@trigger.post("/{event}")
async def trigger_event(event: str, req: TriggerRequest = TriggerRequest()):
    if event not in webhooks.EVENTS:
        raise HTTPException(404, f"Unknown event. Choose from: {', '.join(webhooks.EVENTS)}")
    _check_status(req.status_code)
    payload = webhooks.build_payload(event, req.order_id, req.transfer_id, req.overrides, req.sync_state,
                                     req.status_code)
    results = await _send(method="POST", base_url=req.base_url, path=req.path or webhooks.default_path(event),
                          json_body=payload, raw_body=req.raw_body, headers=req.headers, repeat=req.repeat)
    return {"payload": payload, "results": results}
