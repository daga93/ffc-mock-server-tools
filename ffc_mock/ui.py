"""A simple web page to play FFC by hand: the submitted orders, and for each
one what FFC can do with it (dispatch what was packed, ship part of it,
accept, hold, cancel), each sending the matching webhook.

Plain HTML forms and no extra dependencies; a few lines of JavaScript reload
the page when the mock's orders change. With MOCK_ADMIN_TOKEN set, the browser
asks for a login: any user name, the token as password.
"""
import hashlib
import itertools
import json
import re
import secrets
from html import escape
from typing import Optional
from urllib.parse import parse_qs, quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from . import webhooks
from .config import settings
from .state import STATUS_BY_CODE, in_days, now_iso, state, status_code

_basic = HTTPBasic(auto_error=False)


def require_login(credentials: Optional[HTTPBasicCredentials] = Security(_basic)) -> None:
    if not settings.admin_token:
        return
    if credentials is None or not secrets.compare_digest(
        credentials.password.encode(), settings.admin_token.encode()
    ):
        raise HTTPException(
            401, "Log in with any user name and MOCK_ADMIN_TOKEN as password",
            headers={"WWW-Authenticate": 'Basic realm="ffc-mock"'},
        )


ui = APIRouter(prefix="/ui", tags=["ui"], dependencies=[Depends(require_login)], include_in_schema=False)

# What each button does at "FFC": the webhook it sends and the status it leaves.
STATUS_ACTIONS = {
    "accept": ("order-accepted", "SO-OP", "Accept"),
    "hold": ("order-held", "SO-HO", "Hold"),
    "cancel": ("order-cancelled", "SO-C", "Cancel / reject"),
}

# The statuses this page leaves an order in: what they mean at FFC.
STATUS_NOTES = {
    "SO-OP": "Accepted by FFC, waiting to be picked and packed.",
    "SO-HO": "FFC holds the order (e.g. stock, the address, a check) and doesn't pick it until it is released.",
    "SO-BO": "Part of the order is out of stock. FFC ships what it has as a new order; the rest stays on "
             "this one until the stock arrives.",
    "SO-D": "Dispatched: FFC packed and shipped the order.",
    "SO-C": "Cancelled at FFC: nothing of it ships.",
}

STYLE = """
body { font-family: system-ui, sans-serif; margin: 1.5rem; color: #222; }
table { border-collapse: collapse; margin: .5rem 0 1rem; }
th, td { border: 1px solid #ccc; padding: .3rem .6rem; text-align: left; vertical-align: top; }
th { background: #f3f3f3; }
input[type=number] { width: 5rem; }
.msg { background: #fff6d6; border: 1px solid #e0c060; padding: .5rem .8rem; white-space: pre-wrap; }
.muted { color: #777; font-size: .9rem; }
.ok { color: #1a7f37; } .bad { color: #c62828; }
form.inline { display: inline-block; margin-right: .5rem; }
button { margin: .2rem 0; }
#changed { background: #e7f0ff; border: 1px solid #8ab4f8; padding: .4rem .8rem; }
dl.help { max-width: 52rem; font-size: .9rem; color: #444; }
.howto { max-width: 52rem; font-size: .9rem; background: #f6f8fa; border: 1px solid #d0d7de; padding: .5rem .8rem; margin: .5rem 0; }
.howto ul { margin: .3rem 0; padding-left: 1.3rem; }
code { background: #eef; padding: 0 .2rem; }
dl.help dt { font-weight: 600; margin-top: .6rem; }
dl.help dd { margin-left: 1rem; }
"""

# Reloads the page when the mock's orders change. On an order's page with
# quantities being typed, it only says so instead.
AUTO_REFRESH = """
<script>
let version = null, typing = false;
document.addEventListener('input', () => { typing = true; });
async function poll() {
  try {
    const answer = await (await fetch('/ui/changes', {cache: 'no-store'})).json();
    if (version === null) { version = answer.version; return; }
    if (answer.version === version) return;
    if (typing) { document.getElementById('changed').hidden = false; return; }
    location.replace(location.pathname);
  } catch (e) {}
}
poll();
setInterval(poll, 3000);
</script>
"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset='utf-8'><title>{escape(title)}</title>"
        f"<style>{STYLE}</style></head><body>"
        "<p id='changed' hidden>Orders changed. <a href=''>Reload</a></p>"
        f"{body}{AUTO_REFRESH}</body></html>"
    )


def error_page(path: str, message: str, status: int) -> HTMLResponse:
    """A form on the page FFC refused: why, and the way back. The browser's
    Back keeps what was typed; the order link shows it as saved."""
    match = re.match(r"/ui/orders/(\d+)", path)
    order_link = (
        f" &middot; <a href='/ui/orders/{match.group(1)}'>Order {match.group(1)}, as saved</a>" if match else ""
    )
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset='utf-8'><title>Not done</title>"
        f"<style>{STYLE}</style></head><body><h1>Not done</h1>"
        f"<p class='msg bad'>{escape(message)}</p>"
        "<p><a href='#' onclick='history.back(); return false'>&larr; Back to the form, with what you typed</a>"
        f"{order_link}</p></body></html>",
        status_code=status,
    )


def _status(header: dict) -> str:
    code = status_code(header) or "?"
    label = STATUS_BY_CODE.get(code, {}).get("description", "")
    return f"{escape(code)} <span class='muted'>{escape(label)}</span>"


def _last_action(order: dict) -> str:
    events = order.get("ui_events") or []
    if not events:
        return ""
    last = events[-1]
    return f"{escape(last['event'])}: {_reply(last['reply'])}"


def _reply(answer) -> str:
    if isinstance(answer, int):
        return f"<span class='{'ok' if 200 <= answer < 300 else 'bad'}'>HTTP {answer}</span>"
    return f"<span class='muted'>{escape(str(answer))}</span>"


def _order_or_404(order_id: int) -> dict:
    order = state.orders.get(order_id)
    if not order:
        raise HTTPException(404, "No such order in the mock")
    return order


async def _form(request: Request) -> dict[str, str]:
    """The posted form, parsed by hand (no python-multipart needed)."""
    return {k: v[-1] for k, v in parse_qs((await request.body()).decode()).items()}


def _pack(order: dict, form: dict[str, str]) -> None:
    """Pack the order's packed quantities into the boxes the form asks for."""
    raw = form.get("packages", "").strip() or "1"
    try:
        count = int(float(raw))
    except ValueError:
        raise HTTPException(400, f"Not a number of packages: {raw!r}")
    if not 1 <= count <= 20:
        raise HTTPException(400, "Packages: 1 to 20")
    state.set_packages(order, count, first_without_tracking="no_first_tracking" in form)


_batch_ids = itertools.count(70_000_001)


DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

Batch = tuple[str, Optional[int], str]  # reference, quantity (None: the rest), expiry date or ""


def _batches(order: dict, form: dict[str, str]) -> dict[int, list[Batch]]:
    """Per line, the batches entered: "LOT-A" (all of the line), or several
    as "LOT-A:2, LOT-B:1", each optionally with its expiry, "LOT-A:2:2027-05-01".
    The Expiry field is for those without their own. Empty: none."""
    batches = {}
    for line in order["lines"]:
        code = line["product_code"]
        default_expiry = form.get(f"expiry_{line['id']}", "").strip()
        if default_expiry and not DATE.fullmatch(default_expiry):
            raise HTTPException(400, f"Expiry of {code}: a date (YYYY-MM-DD), not {default_expiry!r}")
        entries = []
        for raw in re.split(r"[,;]", form.get(f"batch_{line['id']}", "")):
            if not raw.strip():
                continue
            parts = [p.strip() for p in raw.split(":")]
            if len(parts) > 3 or not parts[0]:
                raise HTTPException(400, f"Batch of {code}: LOT, LOT:quantity or LOT:quantity:YYYY-MM-DD, not {raw.strip()!r}")
            reference, quantity, expiry = parts[0], (parts[1] if len(parts) > 1 else ""), (parts[2] if len(parts) > 2 else "")
            if quantity and not quantity.isdigit():
                raise HTTPException(400, f"Batch {reference} of {code}: the quantity is a whole number, not {quantity!r}")
            if expiry and not DATE.fullmatch(expiry):
                raise HTTPException(400, f"Batch {reference} of {code}: the expiry is a date (YYYY-MM-DD), not {expiry!r}")
            entries.append((reference, int(quantity) if quantity else None, expiry or default_expiry))
        if default_expiry and not entries:
            raise HTTPException(400, f"Expiry of {code} without a batch: FFC lists an expiry only with its batch. "
                                     "Enter the batch, or clear the expiry.")
        if sum(1 for _ref, qty, _exp in entries if qty is None) > 1:
            raise HTTPException(400, f"Batches of {code}: give each one its quantity, e.g. LOT-A:2, LOT-B:1")
        batches[line["id"]] = entries
    return batches


def _set_batch(line: dict, batches: list[Batch]) -> None:
    """The batches FFC picked the line from, as /order_line_product_batches
    lists them. A batch without a quantity gets what the others leave of the
    packed quantity."""
    given = sum(qty for _ref, qty, _exp in batches if qty is not None)
    rest = max(0, int(line["quantity_packed"]) - given)
    line["batches"] = [{
        "id": next(_batch_ids), "order_line_id": line["id"], "product_identification_id": None,
        "batch_reference": reference, "batch_quantity": rest if qty is None else qty,
        "expiry_date": f"{expiry}T00:00:00" if expiry else in_days(365),
    } for reference, qty, expiry in batches]


def _batch_text(line: dict) -> tuple[str, str]:
    """The line's batches as the Batch field takes them, and the Expiry
    field's value (one batch: its expiry there)."""
    batches = line.get("batches") or []
    if len(batches) == 1:
        return batches[0]["batch_reference"], (batches[0].get("expiry_date") or "")[:10]
    return ", ".join(
        f"{b['batch_reference']}:{b['batch_quantity']}:{(b.get('expiry_date') or '')[:10]}".rstrip(":")
        for b in batches
    ), ""


def _packages(order: dict) -> str:
    if not order["packages"]:
        return "none yet (made at the dispatch)"
    return "<br>".join(
        f"{p['sort_order']}. {escape(p['tracking_number']) if p.get('tracking_number') else '<i>no tracking number yet</i>'}"
        f" <span class='muted'>({p['quantity']:g} units)</span>"
        for p in order["packages"]
    )


# Under the buttons: what FFC does for each.
SHIP_HELP = """
<dl class='help'>
<dt>Dispatch with these quantities (SO-D)</dt>
<dd>FFC ships this order as complete, with the quantities entered as packed, and sends Order
Dispatched.</dd>
<dt>Ship these quantities as a new order, rest on back order</dt>
<dd>FFC ships what it has of an order that is short of stock. The part it ships moves to a
<b>new</b> FFC order (new FFC id and FFC reference, same reference of yours), which is dispatched and
sends its own Order Dispatched. The rest stays on <b>this</b> order, on back order (SO-BO), until the
stock arrives; FFC then dispatches this order with the rest. A quantity above the ordered one: the
new order holds the whole line, and FFC reports packing more than it holds.</dd>
<dt>Packages</dt>
<dd>How many boxes FFC packs the shipment in. FFC lists one package per box, each with its own
tracking number, and can list a box before it has a number.</dd>
<dt>Batch / expiry</dt>
<dd>The batch (lot) FFC picked the line from, and its expiry date (empty: a year from now). FFC picks
the batch itself, as a regular order can't ask for one, and can ship one line from several batches:
it lists each on the order line's batches with its quantity. Several here: <code>LOT-A:2, LOT-B:1</code>,
each optionally with its own expiry, <code>LOT-A:2:2027-05-01</code>. A batch without a quantity gets
the rest of the packed quantity. Empty: the line has none listed.</dd>
</dl>
"""

# Above the lines: how to fill them in.
HOW_TO = """
<div class='howto'>
<b>How to fill in</b>, then click one of the ship buttons below the lines:
<ul>
<li><b>Quantity to ship</b>: what FFC packs of the line. As ordered, or less, more, or 0 (FFC reports
a kit's line as 0 packed).</li>
<li><b>Batch (lot)</b>, plain text:
  <ul>
  <li>one batch for the whole line: <code>LOT-A</code></li>
  <li>several batches: <code>LOT-A:2, LOT-B:1</code> (batch:quantity, separated by commas); the
  quantities should add up to the quantity to ship</li>
  <li>a batch with its own expiry: <code>LOT-A:2:2027-05-01</code> (batch:quantity:YYYY-MM-DD)</li>
  <li>one batch may leave out its quantity: <code>LOT-A:2, LOT-B</code> gives LOT-B the rest</li>
  <li>empty: no batch listed for the line, as for a product FFC doesn't keep by batch (FFC lists one
  for every product it does)</li>
  </ul></li>
<li><b>Expiry</b>: for the batches without their own; empty: a year from now. Only with a batch.</li>
<li><b>Packages</b> (under the lines): how many boxes, each with its own tracking number. Tick
<i>the first without a tracking number yet</i> to leave the first box without one.</li>
<li><b>send the webhook</b>: untick to change the order at FFC without telling your app, as
if the webhook got lost.</li>
<li>To test an order changed at FFC after it was submitted, first use <b>Change the order at FFC</b>
(below the ship buttons): add a line, replace a product or cancel a line, then ship.</li>
</ul>
</div>
"""

EDIT_HELP = """
<dl class='help'>
<dt>Add line / Replace product</dt>
<dd>What someone at FFC does by hand on a submitted order: adds a product (e.g. a free sample or an extra item), or sends another product instead of the one ordered, with the line's quantity. The
order then holds lines that weren't submitted. FFC sends no webhook for an edited order (its webhook
events have none); the change shows when FFC dispatches the order. Then use a ship button above:
the changed lines are filled in to ship as they are. FFC can't change an order it has dispatched or
cancelled.</dd>
<dt>Cancel line</dt>
<dd>Someone at FFC cancels one line, e.g. a product FFC doesn't have, and the rest of the order ships.
FFC's API then lists the order without that line (it deletes it, leaving a gap in the line ids),
and sends no webhook. To cancel the only line, cancel the order (below).</dd>
</dl>
"""

OTHER_HELP = """
<dl class='help'>
<dt>Accept (SO-OP)</dt><dd>FFC accepts the order for picking and sends Order Accepted.</dd>
<dt>Hold (SO-HO)</dt><dd>FFC puts the order on hold and sends Order Held; it isn't picked until
released.</dd>
<dt>Cancel / reject (SO-C)</dt><dd>FFC cancels the order and sends Order Cancelled; nothing of it
ships.</dd>
</dl>
"""


def _quantities(order: dict, form: dict[str, str]) -> dict[int, int]:
    quantities = {}
    for line in order["lines"]:
        raw = form.get(f"qty_{line['id']}", "").strip()
        try:
            quantities[line["id"]] = max(0, int(float(raw))) if raw else 0
        except ValueError:
            raise HTTPException(400, f"Not a number for {line['product_code']}: {raw!r}")
    return quantities


async def _send(event: str, order_id: int, code: str, send: bool) -> str:
    """Move the order to code (as the event does) and, if asked, send the webhook. Kept in the order's history; returns what happened."""
    payload = webhooks.build_payload(event, order_id, None, {}, True, code)
    events = state.orders[order_id].setdefault("ui_events", [])
    if not send:
        events.append({"at": now_iso(), "event": event, "code": code, "reply": "not sent"})
        return f"{event}: order {order_id} is now {code}. No webhook sent."
    try:
        results = await webhooks.send(
            method="POST", base_url=None, path=webhooks.default_path(event), json_body=payload
        )
    except httpx.HTTPError as exc:
        events.append({"at": now_iso(), "event": event, "code": code, "reply": "unreachable"})
        return f"{event}: order {order_id} is now {code}, but the receiver could not be reached: {exc!r}"
    result = results[0]
    events.append({"at": now_iso(), "event": event, "code": code, "reply": result["status_code"]})
    body = result["response_body"]
    body = body if isinstance(body, str) else json.dumps(body)
    return (f"{event}: order {order_id} is now {code}. Webhook to {result['sent_to'].split('?')[0]}: "
            f"the receiver answered {result['status_code']} {body[:300]}")


def _back(order_id: int, message: str) -> RedirectResponse:
    return RedirectResponse(f"/ui/orders/{order_id}?msg={quote(message)}", status_code=303)


@ui.get("/changes")
def changes():
    """A version of the orders, for the page's auto-refresh."""
    seen = sorted(
        (o["header"]["id"], o["header"].get("change_tag"), len(o.get("ui_events") or []))
        for o in state.orders.values()
    )
    return {"version": hashlib.sha1(repr(seen).encode()).hexdigest()[:16]}


@ui.get("", response_class=HTMLResponse)
def orders_page():
    rows = []
    for order in sorted(state.orders.values(), key=lambda o: o["header"]["id"], reverse=True):
        h = order["header"]
        lines = ", ".join(f"{escape(ln['product_code'])} × {ln['quantity']}" for ln in order["lines"])
        rows.append(
            f"<tr><td><a href='/ui/orders/{h['id']}'>{h['id']}</a></td>"
            f"<td>{escape(str(h.get('imported_reference') or ''))}</td><td>{escape(str(h.get('reference') or ''))}</td>"
            f"<td>{escape(str(h.get('channel_id') or ''))}</td><td>{_status(h)}</td>"
            f"<td>{lines}</td><td>{_last_action(order)}</td><td>{escape(str(h.get('date_created') or ''))}</td></tr>"
        )
    table = (
        "<table><tr><th>FFC id</th><th>Your reference</th><th>FFC reference</th><th>Channel</th>"
        "<th>Status</th><th>Lines</th><th>Last action</th><th>Created (UTC)</th></tr>" + "".join(rows) + "</table>"
        if rows else "<p>No orders yet. Submit one with POST /api/orders; it shows here by itself.</p>"
    )
    legend = "".join(
        f"<tr><td>{code}</td><td>{escape(STATUS_BY_CODE[code]['description'])}</td><td>{escape(note)}</td></tr>"
        for code, note in STATUS_NOTES.items()
    )
    return _page("FFC mock: orders", (
        "<h1>FFC mock: orders</h1>"
        f"<p class='muted'>Webhooks go to {escape(settings.webhook_base_url)}"
        f"{' with ?token=' if settings.webhook_token else ''}, signed with WEBHOOK_SIGNING_KEY"
        f"{'' if settings.webhook_signing_key != 'mock-signing-key' else ' (the default mock-signing-key)'}."
        " The page refreshes by itself.</p>" + table
        + "<details><summary class='muted'>Statuses</summary><table><tr><th>Code</th><th>FFC</th>"
        "<th>Meaning at FFC</th></tr>" + legend + "</table></details>"
    ))


@ui.get("/orders/{order_id}", response_class=HTMLResponse)
def order_page(order_id: int, msg: str = ""):
    order = _order_or_404(order_id)
    h = order["header"]
    def batch_inputs(ln):
        text, expiry = _batch_text(ln)
        return (
            f"<td><input name='batch_{ln['id']}' value='{escape(text)}' "
            "size='26' placeholder='LOT-A  or  LOT-A:2, LOT-B:1' form='ship' "
            "title='One batch: LOT-A. Several: LOT-A:2, LOT-B:1. With its own expiry: LOT-A:2:2027-05-01'></td>"
            f"<td><input type='date' name='expiry_{ln['id']}' value='{escape(expiry)}' form='ship'></td>"
        )

    def edited(ln):
        return f"<br><span class='muted'>{escape(ln['edited_at_ffc'])}</span>" if ln.get("edited_at_ffc") else ""

    lines = "".join(
        f"<tr><td>{escape(ln['product_code'])}{edited(ln)}</td><td>{escape(ln.get('product_description') or '')}</td>"
        f"<td>{ln['quantity']}</td><td>{ln['quantity_packed']}</td>"
        f"<td><input type='number' min='0' step='1' name='qty_{ln['id']}' value='{ln['quantity']}' form='ship'></td>"
        f"{batch_inputs(ln)}</tr>"
        for ln in order["lines"]
    )
    related = [
        o["header"]["id"] for o in state.orders.values()
        if o["header"]["imported_reference"] == h["imported_reference"] and o["header"]["id"] != order_id
    ]
    related_links = ", ".join(f"<a href='/ui/orders/{i}'>{i}</a>" for i in related) or "none"
    send_box = "<label><input type='checkbox' name='send' value='1' checked> send the webhook</label>"
    status_buttons = "".join(
        f"<form class='inline' method='post' action='/ui/orders/{order_id}/{action}'>"
        f"<input type='hidden' name='send' value='1'><button>{label} ({code})</button></form>"
        for action, (_event, code, label) in STATUS_ACTIONS.items()
    )
    history = "".join(
        f"<tr><td>{escape(e['at'])}</td><td>{escape(e['event'])}</td><td>{escape(e['code'])}</td>"
        f"<td>{_reply(e['reply'])}</td></tr>"
        for e in reversed(order.get("ui_events") or [])
    )
    note = STATUS_NOTES.get(status_code(h) or "", "")
    line_options = "".join(
        f"<option value='{ln['id']}'>{escape(ln['product_code'])} × {ln['quantity']}</option>"
        for ln in order["lines"]
    )
    edit_forms = (
        "<h2>Change the order at FFC</h2>"
        f"<form class='inline' method='post' action='/ui/orders/{order_id}/add_line'>"
        "Add <input name='code' placeholder='product code' size='14' required> × "
        "<input type='number' name='quantity' min='1' step='1' value='1'> <button>Add line</button></form><br>"
        + (
            f"<form class='inline' method='post' action='/ui/orders/{order_id}/replace_product'>"
            f"On the line <select name='line'>{line_options}</select> put "
            "<input name='code' placeholder='product code' size='14' required> instead "
            "<button>Replace product</button></form><br>"
            f"<form class='inline' method='post' action='/ui/orders/{order_id}/cancel_line'>"
            f"Cancel the line <select name='line'>{line_options}</select> "
            "<button>Cancel line</button></form>"
            if order["lines"] else ""
        )
        + EDIT_HELP
    )
    return _page(f"FFC order {order_id}", (
        "<p><a href='/ui'>← all orders</a></p>"
        f"<h1>FFC order {order_id}</h1>"
        + (f"<div class='msg'>{escape(msg)}</div>" if msg else "")
        + "<table>"
        f"<tr><th>Your reference</th><td>{escape(str(h.get('imported_reference') or ''))}</td></tr>"
        f"<tr><th>Alternative reference</th><td>{escape(str(h.get('alternative_reference') or ''))}</td></tr>"
        f"<tr><th>FFC reference</th><td>{escape(str(h.get('reference') or ''))}</td></tr>"
        f"<tr><th>Store / channel</th><td>{escape(str(h.get('store_id')))} / {escape(str(h.get('channel_id')))}</td></tr>"
        f"<tr><th>Status</th><td>{_status(h)}<br><span class='muted'>{escape(note)}</span></td></tr>"
        f"<tr><th>Dispatched</th><td>{escape(str(h.get('date_dispatched') or ''))}</td></tr>"
        f"<tr><th>Packages</th><td>{_packages(order)}</td></tr>"
        f"<tr><th>Other orders of this reference</th><td>{related_links}</td></tr>"
        "</table>"
        "<h2>Lines</h2>"
        + HOW_TO
        + "<table><tr><th>Product</th><th>Description</th><th>Ordered</th><th>Packed</th><th>Quantity to ship</th>"
        "<th>Batch (lot)</th><th>Expiry</th></tr>"
        + lines + "</table>"
        f"<form id='ship' method='post'>{send_box}<br>"
        "<label>Packages <input type='number' min='1' max='20' step='1' name='packages' value='1'></label> "
        "<label><input type='checkbox' name='no_first_tracking' value='1'> the first without a tracking "
        "number yet</label><br>"
        f"<button formaction='/ui/orders/{order_id}/dispatch'>Dispatch with these quantities (SO-D)</button> "
        f"<button formaction='/ui/orders/{order_id}/part_ship'>Ship these quantities as a new order, rest on back order</button>"
        "</form>" + SHIP_HELP
        + edit_forms
        + "<h2>Other events</h2>" + status_buttons + OTHER_HELP
        + ("<h2>History</h2><table><tr><th>At (UTC)</th><th>Event</th><th>Status</th><th>Reply</th></tr>"
           + history + "</table>" if history else "")
        + "<details><summary class='muted'>What was submitted</summary><pre>"
        + escape(json.dumps(order.get("submitted_body"), indent=2, ensure_ascii=False)) + "</pre></details>"
    ))


@ui.post("/orders/{order_id}/dispatch")
async def dispatch(order_id: int, request: Request):
    order = _order_or_404(order_id)
    form = await _form(request)
    quantities = _quantities(order, form)
    batches = _batches(order, form)
    for line in order["lines"]:
        line["quantity_packed"] = quantities[line["id"]]
        _set_batch(line, batches[line["id"]])
    order["packed_set"] = True
    _pack(order, form)
    return _back(order_id, await _send("order-dispatched", order_id, "SO-D", "send" in form))


@ui.post("/orders/{order_id}/part_ship")
async def part_ship(order_id: int, request: Request):
    order = _order_or_404(order_id)
    form = await _form(request)
    quantities = _quantities(order, form)
    if not any(quantities.values()):
        return _back(order_id, "Nothing to ship: enter a quantity on at least one line.")
    batches = _batches(order, form)
    # The part's lines come in the order of the lines it ships from. Each
    # takes at most the line's quantity from this order; what FFC packed can
    # be more.
    shipped = [(quantities[ln["id"]], batches[ln["id"]]) for ln in order["lines"] if quantities.get(ln["id"])]
    part = state.part_ship(order, quantities)
    for line, (packed, batch) in zip(part["lines"], shipped):
        line["quantity_packed"] = packed
        _set_batch(line, batch)
    part["packed_set"] = True
    _pack(part, form)
    part_id = part["header"]["id"]
    message = await _send("order-dispatched", part_id, "SO-D", "send" in form)
    return _back(part_id, f"Part of order {order_id} shipped as order {part_id}; {order_id} stays on back order.\n{message}")


def _editable(order: dict) -> Optional[str]:
    """Why FFC can't change the order any more, or None."""
    code = status_code(order["header"]) or ""
    if code.endswith("-D") or code.endswith("-C"):
        return f"FFC can't change an order it has dispatched or cancelled ({code})."
    return None


def _product_code(form: dict[str, str]) -> str:
    code = form.get("code", "").strip()
    if not code or len(code) > 64:
        raise HTTPException(400, "A product code is needed (up to 64 characters)")
    return code


@ui.post("/orders/{order_id}/add_line")
async def add_line(order_id: int, request: Request):
    order = _order_or_404(order_id)
    if reason := _editable(order):
        return _back(order_id, reason)
    form = await _form(request)
    code = _product_code(form)
    raw = form.get("quantity", "").strip() or "1"
    if not raw.isdigit() or int(raw) < 1:
        raise HTTPException(400, f"Quantity: a whole number from 1, not {raw!r}")
    state.add_line(order, code, int(raw))
    _note(order, "line added at FFC", f"{code} × {raw}")
    return _back(order_id, f"FFC added {code} × {raw} to order {order_id}. No webhook: FFC sends none "
                           "for an edited order. Ship it with a button above.")


@ui.post("/orders/{order_id}/replace_product")
async def replace_product(order_id: int, request: Request):
    order = _order_or_404(order_id)
    if reason := _editable(order):
        return _back(order_id, reason)
    form = await _form(request)
    code = _product_code(form)
    line = next((ln for ln in order["lines"] if str(ln["id"]) == form.get("line", "")), None)
    if line is None:
        raise HTTPException(400, "No such line on this order")
    was = line["product_code"]
    state.replace_product(order, line, code)
    _note(order, "product replaced at FFC", f"{was} → {code} × {line['quantity']}")
    return _back(order_id, f"FFC put {code} on the line of {was} (× {line['quantity']}) in order {order_id}. "
                           "No webhook: FFC sends none for an edited order. Ship it with a button above.")


@ui.post("/orders/{order_id}/cancel_line")
async def cancel_line(order_id: int, request: Request):
    order = _order_or_404(order_id)
    if reason := _editable(order):
        return _back(order_id, reason)
    form = await _form(request)
    line = next((ln for ln in order["lines"] if str(ln["id"]) == form.get("line", "")), None)
    if line is None:
        raise HTTPException(400, "No such line on this order")
    if len(order["lines"]) == 1:
        return _back(order_id, "That is the order's only line: cancel the order instead (Cancel / reject).")
    state.cancel_line(order, line)
    _note(order, "line cancelled at FFC", f"{line['product_code']} × {line['quantity']}")
    return _back(order_id, f"FFC cancelled the line {line['product_code']} × {line['quantity']} of order "
                           f"{order_id}: its API no longer lists it. No webhook: FFC sends none for an "
                           "edited order. Ship the rest with a button above.")


def _note(order: dict, event: str, detail: str) -> None:
    """A change at FFC without a webhook, in the order's history."""
    order.setdefault("ui_events", []).append(
        {"at": now_iso(), "event": f"{event}: {detail}", "code": status_code(order["header"]) or "",
         "reply": "no webhook"}
    )


@ui.post("/orders/{order_id}/{action}")
async def status_action(order_id: int, action: str, request: Request):
    _order_or_404(order_id)
    if action not in STATUS_ACTIONS:
        raise HTTPException(404, "Unknown action")
    event, code, _label = STATUS_ACTIONS[action]
    form = await _form(request)
    return _back(order_id, await _send(event, order_id, code, "send" in form))
