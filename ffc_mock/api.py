"""The mocked FFC REST API. Shapes follow the public API spec; list endpoints
page like FFC's (offset/limit up to 100, {"data", "paging_info"})."""
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request

from .state import RETURN_REASONS, STATUS_BY_ID, STATUSES, state

router = APIRouter(prefix="/api", tags=["ffc"])

INTERNAL_LINE_KEYS = {"batches", "edited_at_ffc"}


def _not_found(what: str):
    raise HTTPException(404, detail={"message": f"{what} not found"})


def _page(items: list, offset: int, limit: int) -> dict:
    page = items[offset: offset + limit]
    return {"data": page, "paging_info": {"fetched": len(page), "limit": limit, "offset": offset, "total": len(items)}}


def _order(order_id: int) -> dict:
    return state.orders.get(order_id) or _not_found("Order")


def _public_line(line: dict) -> dict:
    return {k: v for k, v in line.items() if k not in INTERNAL_LINE_KEYS}


@router.get("/products/{product_id}/stock_at_store")
def stock_at_store(product_id: int):
    items = [s for s in state.stock_levels if s["product_id"] == product_id]
    return {"data": items} if state.options["stock_at_store_wrapped"] else items


@router.get("/stores/{store_id}/store_product_stock_levels")
def store_product_stock_levels(store_id: int, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    items = [s for s in state.stock_levels if s["stock_store_id"] == store_id]
    return _page(items, offset, limit)


@router.get("/products/{product_id}/stock_by_batch")
def stock_by_batch(product_id: int):
    items = [{k: v for k, v in b.items() if k != "product_id"}
             for b in state.batches if b["product_id"] == product_id]
    return {"data": items} if state.options["stock_by_batch_wrapped"] else items


@router.get("/inventory_transfers/{transfer_id}")
def inventory_transfer(transfer_id: int):
    t = state.transfers.get(transfer_id) or _not_found("Inventory transfer")
    return {**t["header"], "inventory_transfer_lines": t["lines"]}


@router.get("/inventory_transfers/{transfer_id}/lines")
def inventory_transfer_lines(
    transfer_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    include_batch_information: bool = False,
):
    t = state.transfers.get(transfer_id) or _not_found("Inventory transfer")
    lines = t["lines"]
    if not include_batch_information:
        lines = [{k: v for k, v in ln.items() if k not in ("expiry_date", "batch_reference")} for ln in lines]
    return _page(lines, offset, limit)


@router.get("/statuses")
def statuses():
    """A bare list, as FFC answers."""
    return STATUSES


@router.get("/statuses/{status_id}")
def status(status_id: int):
    return STATUS_BY_ID.get(status_id) or _not_found("Status")


@router.get("/orders/{order_id}")
def get_order(order_id: int):
    """The order header: a status_id and status_key, no status code."""
    return _order(order_id)["header"]


@router.get("/orders/{order_id}/packages")
def order_packages(order_id: int, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return _page(_order(order_id)["packages"], offset, limit)


@router.get("/orders/{order_id}/order_lines")
def order_lines(order_id: int, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                include_batch_information: bool = False):
    return _page([_public_line(ln) for ln in _order(order_id)["lines"]], offset, limit)


@router.get("/order_lines/{line_id}/order_line_product_batches")
def order_line_batches(line_id: int):
    line = state.line_by_id(line_id) or _not_found("Order line")
    return line["batches"]


@router.get("/orders/{order_id}/returns")
def order_returns(order_id: int, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    _order(order_id)
    items = [r["header"] for r in state.returns.values() if r["header"]["order_id"] == order_id]
    return _page(items, offset, limit)


@router.get("/returns")
def returns(
    store_id: Optional[int] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    status_key: Optional[str] = None,
    search_term: Optional[str] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
):
    """Filters on date_created; whether FFC's from_date looks at the creation
    or the last change is not known yet."""
    items = []
    for r in state.returns.values():
        h = r["header"]
        if store_id is not None and h["store_id"] != store_id:
            continue
        if from_date and h["date_created"] < from_date:
            continue
        if to_date and h["date_created"][:len(to_date)] > to_date:
            continue
        if status_key and h["status_key"] != status_key:
            continue
        if search_term and not any(search_term in (h.get(k) or "") for k in (
                "reference", "imported_reference", "order_reference", "order_imported_reference")):
            continue
        items.append(h)
    return _page(items, offset, limit)


@router.get("/returns/{return_id}")
def get_return(return_id: int):
    ret = state.returns.get(return_id) or _not_found("Return")
    return ret["header"]


@router.get("/returns/{return_id}/lines")
def return_lines(return_id: int, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    ret = state.returns.get(return_id) or _not_found("Return")
    return _page(ret["lines"], offset, limit)


@router.get("/return_reasons")
def return_reasons():
    return RETURN_REASONS


# ---- order submission / connection test, mounted on every configured path ----

def list_orders(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                search_term: Optional[str] = None):
    """List orders; also usable as a connection check. With
    search_term, a text search on the references."""
    headers = [o["header"] for o in state.orders.values()]
    if search_term:
        headers = [h for h in headers if any(
            search_term in str(h.get(k) or "") for k in ("reference", "imported_reference", "alternative_reference"))]
    return _page(headers, offset, limit)


async def submit_order(request: Request):
    """Order submission. Answers the created order."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, detail={"message": "Request body is not valid JSON"})
    if not isinstance(body, dict):
        raise HTTPException(400, detail={"message": "Request body must be an object"})
    return state.create_order(body)["header"]
