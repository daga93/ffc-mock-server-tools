"""In-memory, per-run mutable state. Reset with POST /admin/reset.

Record shapes follow FFC's public API spec (https://www.fulfilmentcrowd.dev/);
what the spec doesn't settle is a best guess. All data here is made up.
"""
import copy
import fnmatch
import itertools
import json
import secrets
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .config import settings

STORE_ID = 100
QUARANTINE_STORE_ID = 101

# What GET /api/statuses serves. The ids are made up.
STATUSES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "data" / "statuses.json").read_text()
)
STATUS_BY_CODE = {s["code"]: s for s in STATUSES}
STATUS_BY_ID = {s["id"]: s for s in STATUSES}

# status_key per code. A status_key is a group of statuses, not a status;
# for codes not listed here it is a guess.
KNOWN_STATUS_KEYS = {
    "SO-DFT": "draft_orders",
    "SO-OP": "all_orders",
    "SO-PREP": "all_orders",
    "SO-P": "packed_orders",
    "SO-HO": "held_orders",
    "SO-D": "dispatched_orders",
    "IT-TR": "received_inventory_transfers",
    "RW-C": "rework_completed",
}

# Return reasons are made up.
RETURN_REASONS = [
    {"id": 1, "active": True, "code": "MOCK-UNWANTED", "description": "No longer wanted (mock)"},
    {"id": 2, "active": True, "code": "MOCK-DAMAGED", "description": "Damaged in transit (mock)"},
]

# A made-up inbound transfer (status received).
SAMPLE_TRANSFER: dict[str, Any] = {
    "id": 100001, "reference": "1000-50000001", "supplier_id": 5001, "store_id": 100,
    "currency_id": 1, "shipment_number": "SHIP-000001", "number_of_pallets": 0,
    "number_of_cartons": 6, "number_of_skus": 3, "total_quantity": 100,
    "expected_arrival_date": "2026-01-17T00:00:00", "booking_required": False,
    "date_created": "2026-01-15T12:00:00", "transaction_date": "2026-01-15T00:00:00",
    "status_key": "received_inventory_transfers", "status_id": STATUS_BY_CODE["IT-TR"]["id"],
    "supplier_address_line1": "1 Example Street", "supplier_address_line2": "Sample Town",
    "supplier_address_line3": "Exampleland", "supplier_contact_name": "Jane Doe",
    "supplier_organisation_name": "Example Supplier Ltd",
    "supplier_country_id": 11, "supplier_postcode": "00000",
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return _utcnow().strftime("%Y-%m-%dT%H:%M:%S")


def today_iso() -> str:
    return _utcnow().strftime("%Y-%m-%dT00:00:00")


def in_days(days: int) -> str:
    return (_utcnow() + timedelta(days=days)).strftime("%Y-%m-%dT00:00:00")


def change_tag() -> str:
    """FFC's row version: 16 upper-case hex digits."""
    return secrets.token_hex(8).upper()


def status_fields(code: str, guessed_key: str) -> dict[str, Any]:
    """status_id and status_key for a status code (KeyError if FFC has no such code)."""
    status = STATUS_BY_CODE[code]
    key = KNOWN_STATUS_KEYS.get(code)
    if key is None:
        key = "custom_orders_all" if code.startswith("CO-") else guessed_key
    return {"status_id": status["id"], "status_key": key}


def status_code(record: dict) -> Optional[str]:
    status = STATUS_BY_ID.get(record.get("status_id"))
    return status["code"] if status else None


def _seed() -> dict[str, Any]:
    products = {"SKU-001": 1001, "SKU-002": 1002, "SKU-003": 1003}
    stock_levels = [
        {"id": 5000 + i, "stock_store_id": STORE_ID, "product_id": pid,
         "available_stock": avail, "physical_stock": phys, "country_id": 11}
        for i, (pid, avail, phys) in enumerate([(1001, 140, 150), (1002, 50, 50), (1003, 300, 310)])
    ]
    batches = [
        {"id": 9001, "product_id": 1001, "stock_store_id": STORE_ID, "free_stock": 100,
         "expiry_date": in_days(400), "batch_reference": "LOT-A"},
        {"id": 9002, "product_id": 1001, "stock_store_id": STORE_ID, "free_stock": 40,
         "expiry_date": in_days(200), "batch_reference": "LOT-B"},
        # quarantine store: your app must skip this one (stock_store_id mismatch)
        {"id": 9003, "product_id": 1001, "stock_store_id": QUARANTINE_STORE_ID, "free_stock": 25,
         "expiry_date": in_days(400), "batch_reference": "LOT-Q"},
        {"id": 9004, "product_id": 1002, "stock_store_id": STORE_ID, "free_stock": 50,
         "expiry_date": in_days(300), "batch_reference": "LOT-C"},
    ]
    return {
        "options": {"stock_at_store_wrapped": True, "stock_by_batch_wrapped": False},
        "products": products,
        "stock_levels": stock_levels,
        "batches": batches,
        "transfers": {
            SAMPLE_TRANSFER["id"]: {
                "header": copy.deepcopy(SAMPLE_TRANSFER),
                "lines": make_transfer_lines(SAMPLE_TRANSFER["id"], products),
            }
        },
        "orders": {},
        "returns": {},
        "failures": [],
    }


def make_transfer_lines(transfer_id: int, products: dict[str, int]) -> list[dict]:
    qtys = [60, 30, 10]  # sums to 100, matching the sample header
    lines = []
    for i, ((code, pid), qty) in enumerate(zip(products.items(), qtys)):
        lines.append({
            "id": transfer_id * 10 + i, "change_tag": "", "imported_reference": "",
            "inventory_transfer_id": transfer_id, "line_description": "", "line_value": 0,
            "price": 0, "product_code": code, "product_description": f"Mock product {code}",
            "product_id": pid, "quantity": qty, "sort_order": i,
            "expiry_date": in_days(365), "batch_reference": f"IN-{transfer_id}-{i + 1}",
            "product_identification_id": 0,
        })
    return lines


def _first_order_id() -> int:
    """Order ids start from the clock, so a restarted mock never reuses an id
    your app already holds for an earlier order (8 digits, like FFC's)."""
    return 10_000_000 + int(time.time()) * 10 % 90_000_000


# Delivery address fields FFC takes when an order is created. It answers the
# customer address with the same values; customer_address_* sent in are ignored.
ADDRESS_FIELDS = ("contact_name", "line1", "line2", "line3", "line4", "line5", "postcode",
                  "contact_email", "contact_phone", "contact_mobile")


class State:
    def __init__(self) -> None:
        self.requests: deque[dict] = deque(maxlen=200)
        self._order_ids = itertools.count(_first_order_id())
        self._references = itertools.count(50_000_000 + int(time.time()) % 1_000_000)
        self._line_ids = itertools.count(800001)
        self._package_ids = itertools.count(500_001)
        self._return_ids = itertools.count(700001)
        self._return_line_ids = itertools.count(710001)
        self.reset()

    # ---- lifecycle -------------------------------------------------------
    def reset(self) -> None:
        data = _seed()
        if settings.seed_file:
            with open(settings.seed_file) as fh:
                data = {**data, **json.load(fh)}
        self.load(data)
        self.requests.clear()

    def load(self, data: dict[str, Any]) -> None:
        self.options = data["options"]
        self.products = data["products"]
        self.stock_levels = data["stock_levels"]
        self.batches = data["batches"]
        # JSON keys are strings; normalise ids back to int.
        self.transfers = {int(k): v for k, v in data["transfers"].items()}
        self.orders = {int(k): v for k, v in data["orders"].items()}
        self.returns = {int(k): v for k, v in data.get("returns", {}).items()}
        self.failures = data["failures"]

    def snapshot(self) -> dict[str, Any]:
        return {
            "options": self.options, "products": self.products,
            "stock_levels": self.stock_levels, "batches": self.batches,
            "transfers": self.transfers, "orders": self.orders, "returns": self.returns,
            "failures": self.failures,
        }

    # ---- stock -----------------------------------------------------------
    def upsert_stock(self, item: dict) -> dict:
        for s in self.stock_levels:
            if s["product_id"] == item["product_id"] and s["stock_store_id"] == item["stock_store_id"]:
                s.update(item)
                return s
        item.setdefault("id", 5000 + len(self.stock_levels) + 1)
        item.setdefault("country_id", 11)
        item.setdefault("physical_stock", item.get("available_stock", 0))
        self.stock_levels.append(item)
        return item

    def upsert_batch(self, item: dict) -> dict:
        for b in self.batches:
            if (b["product_id"], b["stock_store_id"], b["batch_reference"]) == (
                item["product_id"], item["stock_store_id"], item["batch_reference"]
            ):
                b.update(item)
                return b
        item.setdefault("id", 9000 + len(self.batches) + 1)
        item.setdefault("expiry_date", in_days(365))
        self.batches.append(item)
        return item

    def delete_product_stock(self, product_id: int) -> None:
        """Make a product 'missing in FFC' (no bulk row, no fallback row, no batches)."""
        self.stock_levels = [s for s in self.stock_levels if s["product_id"] != product_id]
        self.batches = [b for b in self.batches if b["product_id"] != product_id]

    # ---- orders ----------------------------------------------------------
    def product_id_for(self, code: str) -> int:
        if code not in self.products:
            self.products[code] = 2000 + len(self.products) + 1
        return self.products[code]

    def create_order(self, body: dict, order_id: Optional[int] = None) -> dict:
        """An order as FFC holds it after POST /api/orders. FFC gives it its own
        reference ("1000-…") and keeps the one sent  in
        imported_reference."""
        order_id = order_id or next(self._order_ids)
        lines = [
            self._new_line(order_id, ol.get("product_code", ""), int(ol.get("quantity") or 0),
                           float(ol.get("price") or 0), sort_order)
            for sort_order, ol in enumerate(body.get("order_lines") or [], 1)
        ]
        quantity = float(sum(ln["quantity"] for ln in lines))
        header: dict[str, Any] = {
            "id": order_id,
            "change_tag": change_tag(),
            "reference": f"1000-{next(self._references)}",
            "imported_reference": body.get("imported_reference") or body.get("reference") or f"MOCK-{order_id}",
            "alternative_reference": body.get("alternative_reference") or "",
            **status_fields("SO-OP", "all_orders"),
            "date_created": now_iso(),
            "transaction_date": today_iso(),
            "total_order_value": round(sum(ln["line_value"] for ln in lines), 2),
            "currency_id": 1,
            "customer_id": 1_000_000 + order_id % 1_000_000,
        }
        for prefix in ("customer", "delivery"):
            for field in ADDRESS_FIELDS:
                value = body.get(f"delivery_address_{field}")
                if value is not None:
                    header[f"{prefix}_address_{field}"] = value
            header[f"{prefix}_address_country_id"] = 10
            if prefix == "customer":
                header["delivery_address_id"] = header["customer_id"]
        header.update({
            "store_id": body.get("store_id"),
            "channel_id": body.get("channel_id"),
            "carrier_service_level_id": 302,
            "part_ship": False,
            "quantity": quantity,
            "reserved_quantity": quantity,
            "cancellation_requested": False,
            "discount_surcharge_value": 0.0,
            "override_warehouse": bool(body.get("override_warehouse")),
            "total_order_tax": 0.0,
            "dispatch_value": float(body.get("dispatch_service_charge") or 0.0),
            "dispatch_tax": 0.0,
        })
        order = {"header": header, "packages": [], "lines": lines, "submitted_body": body}
        self.orders[order_id] = order
        return order

    def _new_line(self, order_id: int, code: str, quantity: int, price: float, sort_order: int) -> dict:
        return {
            "id": next(self._line_ids), "change_tag": change_tag(),
            "discount_surcharge_type": "discount_percentage", "line_level": 0,
            "line_tax": 0.0, "line_value": round(price * quantity, 2), "order_id": order_id,
            "price": price, "product_code": code, "product_cost": 0.0,
            "product_description": f"Mock product {code}",
            "product_id": self.product_id_for(code), "quantity": quantity,
            "quantity_packed": 0, "reserved_quantity": quantity, "sort_order": sort_order,
            "batches": [],  # internal: served by /order_line_product_batches
        }

    def _order_totals(self, order: dict) -> None:
        header = order["header"]
        header.update(
            quantity=float(sum(ln["quantity"] for ln in order["lines"])),
            reserved_quantity=float(sum(ln["reserved_quantity"] for ln in order["lines"])),
            total_order_value=round(sum(ln["line_value"] for ln in order["lines"]), 2),
            change_tag=change_tag(),
        )

    def add_line(self, order: dict, code: str, quantity: int, price: float = 0.0) -> dict:
        """Someone at FFC adds a line to a submitted order (FFC's portal):
        the order then holds a product that wasn't submitted. FFC has no webhook
        for an edited order."""
        sort_order = max((ln["sort_order"] for ln in order["lines"]), default=0) + 1
        line = self._new_line(order["header"]["id"], code, quantity, price, sort_order)
        line["edited_at_ffc"] = "added at FFC"  # internal, for the page
        order["lines"].append(line)
        self._order_totals(order)
        return line

    def replace_product(self, order: dict, line: dict, code: str) -> None:
        """Someone at FFC puts another product on a line of a submitted order, keeping its quantity."""
        was = line["product_code"]
        line.update(
            product_code=code, product_id=self.product_id_for(code),
            product_description=f"Mock product {code}", change_tag=change_tag(), batches=[],
            edited_at_ffc=f"replaced {was} at FFC",
        )
        self._order_totals(order)

    def cancel_line(self, order: dict, line: dict) -> None:
        """Someone at FFC cancels a line of a submitted order (e.g. a product
        FFC doesn't have): FFC's API deletes the line from the order's lines,
        leaving a gap in the line ids."""
        order["lines"].remove(line)
        self._order_totals(order)

    def part_ship(self, order: dict, line_quantities: dict[int, int]) -> dict:
        """FFC ships part of an order on back order: the
        part moves to a new order (new id and FFC reference, same
        imported_reference); the rest stays on the original order, on back
        order. Each order shows its own share of the lines: a line moves at
        most its quantity (line_quantities can say more, which the caller
        reports as packed)."""
        new_id = next(self._order_ids)
        header = dict(order["header"], id=new_id, change_tag=change_tag(),
                      reference=f"1000-{next(self._references)}", date_created=now_iso())
        lines = []
        for line in order["lines"]:
            qty = int(line_quantities.get(line["id"], 0))
            if not qty:
                continue
            qty = min(qty, line["quantity"])
            line["quantity"] -= qty
            line["reserved_quantity"] = 0
            lines.append(dict(line, id=next(self._line_ids), change_tag=change_tag(), order_id=new_id,
                              quantity=qty, reserved_quantity=qty, quantity_packed=0, batches=[]))
        order["lines"] = [ln for ln in order["lines"] if ln["quantity"]]
        for target, its_lines in ((header, lines), (order["header"], order["lines"])):
            target["quantity"] = float(sum(ln["quantity"] for ln in its_lines))
            target["reserved_quantity"] = float(sum(ln["reserved_quantity"] for ln in its_lines))
        self.set_order_status(order, "SO-BO")
        new = {"header": header, "packages": [], "lines": lines, "submitted_body": None}
        self.orders[new_id] = new
        return new

    def find_order(self, order_id: Optional[int] = None, imported_reference: Optional[str] = None) -> Optional[dict]:
        if order_id is not None:
            return self.orders.get(order_id)
        if imported_reference:
            return next((o for o in self.orders.values()
                         if o["header"]["imported_reference"] == imported_reference), None)
        return list(self.orders.values())[-1] if self.orders else None

    def line_by_id(self, line_id: int) -> Optional[dict]:
        for o in self.orders.values():
            for ln in o["lines"]:
                if ln["id"] == line_id:
                    return ln
        return None

    def set_order_status(self, order: dict, code: str) -> None:
        header = order["header"]
        header.update(status_fields(code, "all_orders"), change_tag=change_tag())
        if code.endswith("-HO"):
            header.setdefault("hold_reason_id", 304)
        else:
            header.pop("hold_reason_id", None)
        if code.endswith("-C"):
            header["date_cancelled"] = now_iso()

    def dispatch_order(self, order: dict, code: str = "SO-D") -> None:
        """What a dispatch does at FFC: the status, the dispatch dates and
        carrier, every line packed (unless packed quantities were set), and a
        package with a tracking number."""
        self.set_order_status(order, code)
        header = order["header"]
        header.update({
            "date_sent_to_warehouse": header.get("date_sent_to_warehouse") or now_iso(),
            "date_dispatched": now_iso(),
            "carrier_id": 300,
            "carrier_service_id": 301,
            "expected_delivery_date": in_days(7),
        })
        # Packs everything, unless line_quantities said what was packed. A 0 set
        # there stays: FFC never reports a kit line as packed.
        if not order.get("packed_set") and not any(ln["quantity_packed"] for ln in order["lines"]):
            for ln in order["lines"]:
                ln["quantity_packed"] = ln["quantity"]
        if not order["packages"]:
            self.set_packages(order, 1)

    def set_packages(self, order: dict, count: int, first_without_tracking: bool = False) -> None:
        """Pack what the order's lines say was packed into count boxes, each
        with its own tracking number (FFC lists one package per box). With
        first_without_tracking the first box has no number yet, as when FFC
        adds the numbers one by one. A dispatch keeps the packages set here."""
        header = order["header"]
        count = max(1, count)
        packed = int(sum(ln["quantity_packed"] for ln in order["lines"]))
        base, extra = divmod(packed, count)
        order["packages"] = []
        for n in range(1, count + 1):
            tracking = f"MOCK-TRK-{header['id']}" + (f"-{n}" if count > 1 else "")
            if n == 1 and first_without_tracking:
                tracking = None
            order["packages"].append({
                "carrier_id": 300, "carrier_service_id": 301, "depth": 150.0, "height": 250.0,
                "id": next(self._package_ids), "package_type_id": 303,
                "package_value": round(header["total_order_value"] / count, 2),
                "quantity": float(base + (1 if n <= extra else 0)),
                "sort_order": n, "tracking_number": tracking,
                "tracking_url": f"https://track.example.invalid/{tracking}" if tracking else None,
                "weight": 1000.0, "width": 200.0,
            })

    # ---- returns ---------------------------------------------------------
    def create_return(self, order: dict, lines: list[dict], code: str = "RTN-RE") -> dict:
        """A customer return of an order, shaped like GET /api/returns. Its
        status_key is a guess (no real return seen yet)."""
        header = order["header"]
        return_id = next(self._return_ids)
        return_lines = []
        for sort_order, ln in enumerate(lines, 1):
            product_code = ln["product_code"]
            order_line = next((o for o in order["lines"] if o["product_code"] == product_code), {})
            price = float(ln.get("price", order_line.get("price", 0.0)))
            quantity = int(ln.get("quantity") or 1)
            return_lines.append({
                "id": next(self._return_line_ids), "line_value": round(price * quantity, 2),
                "price": price, "product_code": product_code,
                "product_description": order_line.get("product_description", f"Mock product {product_code}"),
                "product_id": self.product_id_for(product_code), "quantity": quantity, "return_id": return_id,
                "return_reason_id": ln.get("return_reason_id", 1), "sort_order": sort_order,
                "comments": ln.get("comments", ""), "return_action": ln.get("return_action", 1),
                "replacement_product_id": ln.get("replacement_product_id"),
                "replacement_product_code": ln.get("replacement_product_code"),
                "replacement_product_description": None,
                "discount_surcharge_type": "discount_percentage",
                "discount_surcharge_percentage": 0.0, "damaged": bool(ln.get("damaged")),
            })
        ret = {
            "id": return_id,
            "reference": f"1000-{next(self._references)}",
            "imported_reference": "",
            "quantity": float(sum(ln["quantity"] for ln in return_lines)),
            "order_id": header["id"],
            "order_reference": header["reference"],
            "order_imported_reference": header["imported_reference"],
            "date_created": now_iso(),
            "transaction_date": today_iso(),
            "store_id": header.get("store_id"),
            **status_fields(code, "returns"),
            "channel_id": header.get("channel_id"),
            **{k: v for k, v in header.items() if "_address_" in k},
            "comments": "",
            "time_estimate": 0,
            "currency_id": header.get("currency_id"),
            "complete_by_date": in_days(14),
            "completed": False,
            "archived": False,
            "retailer_comments": "",
            "order_issue_id": None,
            "completed_order_issue_id": None,
        }
        self.returns[return_id] = {"header": ret, "lines": return_lines}
        return self.returns[return_id]

    # ---- failure rules ---------------------------------------------------
    def add_failure(self, rule: dict) -> dict:
        rule = {"id": uuid.uuid4().hex[:8], "hits": 0, **rule}
        self.failures.append(rule)
        return rule

    def match_failure(self, method: str, path: str) -> Optional[dict]:
        for rule in self.failures:
            if rule.get("method") and rule["method"].upper() != method.upper():
                continue
            if not fnmatch.fnmatch(path, rule["path"]):
                continue
            rule["hits"] += 1
            if rule.get("times") is not None:
                rule["times"] -= 1
                if rule["times"] <= 0:
                    self.failures.remove(rule)
            return rule
        return None


state = State()
