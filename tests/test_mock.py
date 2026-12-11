import hashlib
import hmac

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from ffc_mock import webhooks
from ffc_mock.main import app
from ffc_mock.state import state

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset():
    state.reset()
    yield


def test_connection_and_submit_order():
    assert client.get("/api/orders").status_code == 200
    assert client.get("/").status_code == 200
    r = client.post("/api/orders", json={"reference": "ORDER-42", "order_lines": [{"product_code": "SKU-001", "quantity": 2}]})
    assert r.status_code == 200
    # FFC gives the order its own reference and keeps the caller's in imported_reference.
    assert r.json()["reference"].startswith("1000-") and r.json()["imported_reference"] == "ORDER-42"
    oid = r.json()["id"]
    order = client.get(f"/api/orders/{oid}").json()
    assert "status" not in order
    assert (order["status_id"], order["status_key"]) == (7006, "all_orders")  # SO-OP
    page = client.get(f"/api/orders/{oid}/order_lines").json()
    lines = page["data"]
    assert page["paging_info"] == {"fetched": 1, "limit": 50, "offset": 0, "total": 1}
    assert lines[0]["product_code"] == "SKU-001"
    assert (lines[0]["quantity"], lines[0]["quantity_packed"]) == (2, 0)
    assert "batches" not in lines[0]
    assert client.get(f"/api/order_lines/{lines[0]['id']}/order_line_product_batches").json() == []
    # submitted body is inspectable
    assert client.get("/admin/requests").json()[-1]["path"] != ""


def test_store_levels_paginate_and_filter():
    client.put("/admin/stock", json=[{"product_id": 1001, "stock_store_id": 999, "available_stock": 7}])
    p1 = client.get("/api/stores/100/store_product_stock_levels?offset=0&limit=2").json()["data"]
    p2 = client.get("/api/stores/100/store_product_stock_levels?offset=2&limit=2").json()["data"]
    assert len(p1) == 2 and len(p2) == 1
    both = client.get("/api/products/1001/stock_at_store").json()["data"]
    assert {s["stock_store_id"] for s in both} == {100, 999}


def test_batches_zeroing_and_wrapping():
    client.put("/admin/batches", json=[{"product_id": 1001, "stock_store_id": 100, "batch_reference": "LOT-A", "free_stock": 0}])
    batches = client.get("/api/products/1001/stock_by_batch").json()
    assert isinstance(batches, list)
    assert next(b for b in batches if b["batch_reference"] == "LOT-A")["free_stock"] == 0
    assert {b["stock_store_id"] for b in batches} == {100, 101}
    client.patch("/admin/options", json={"stock_by_batch_wrapped": True})
    assert "data" in client.get("/api/products/1001/stock_by_batch").json()


def test_transfer_lines_batch_info_toggle():
    url = "/api/inventory_transfers/100001/lines"
    with_b = client.get(url, params={"include_batch_information": True}).json()["data"]
    without = client.get(url).json()["data"]
    assert "batch_reference" in with_b[0] and "batch_reference" not in without[0]
    assert sum(ln["quantity"] for ln in with_b) == 100
    assert client.get("/api/inventory_transfers/1").status_code == 404


def test_failure_modes_and_times():
    client.post("/admin/failures", json={"path": "/api/products/*/stock_by_batch", "mode": "status", "status_code": 404, "times": 1})
    assert client.get("/api/products/1001/stock_by_batch").status_code == 404
    assert client.get("/api/products/1001/stock_by_batch").status_code == 200  # rule self-removed

    client.post("/admin/failures", json={"path": "/api/products/*/stock_at_store", "mode": "malformed_json"})
    r = client.get("/api/products/1001/stock_at_store")
    assert r.status_code == 200
    with pytest.raises(ValueError):
        r.json()


def test_api_key_enforced(monkeypatch):
    from ffc_mock.config import settings
    monkeypatch.setattr(settings, "api_key", "secret")
    assert client.get("/api/orders").status_code == 401
    assert client.get("/api/orders", headers={"fulfilmentcrowd-api-key": "secret"}).status_code == 200


def test_admin_token(monkeypatch):
    from ffc_mock.config import settings
    monkeypatch.setattr(settings, "admin_token", "tok")
    assert client.get("/admin/state").status_code == 401
    assert client.get("/admin/state", headers={"x-admin-token": "tok"}).status_code == 200


@pytest.fixture
def fake_app(monkeypatch):
    received = []
    receiver = FastAPI()

    @receiver.api_route("/fulfillment/{p:path}", methods=["GET", "POST", "PUT", "PATCH"])
    async def catch(p: str, request: Request):
        received.append({"path": f"/fulfillment/{p}", "method": request.method, "query": dict(request.query_params),
                         "headers": dict(request.headers), "body": (await request.body()).decode()})
        return {"ok": True}

    monkeypatch.setattr(webhooks, "make_client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=receiver), timeout=5))
    return received


def test_trigger_transfer_received_uses_sample_transfer(fake_app):
    r = client.post("/trigger/inventory-transfer-received")
    assert r.status_code == 200, r.text
    assert fake_app[0]["path"] == "/fulfillment/stock/received"
    payload = r.json()["payload"]
    assert payload["id"] == 100001 and payload["status_key"] == "received_inventory_transfers"
    assert payload["supplier_postcode"] == "00000"


def test_trigger_unknown_transfer_registers_it_for_callbacks(fake_app):
    client.post("/trigger/inventory-transfer-received", json={"transfer_id": 424242})
    lines = client.get("/api/inventory_transfers/424242/lines").json()["data"]
    assert len(lines) == 3


def test_trigger_order_dispatched_syncs_state(fake_app):
    oid = client.post("/api/orders", json={"reference": "ORDER-7", "order_lines": [{"product_code": "SKU-001", "quantity": 3}]}).json()["id"]
    r = client.post("/trigger/order-dispatched")
    payload = r.json()["payload"]
    assert payload["id"] == oid
    # Flat, like FFC's: no status code, no nested order, your reference in imported_reference.
    assert "status" not in payload and "order" not in payload
    assert (payload["status_id"], payload["status_key"]) == (7003, "dispatched_orders")
    assert payload["imported_reference"] == "ORDER-7" and payload["date_dispatched"]
    assert fake_app[0]["path"] == "/fulfillment/order/dispatched"
    assert client.get(f"/api/orders/{oid}").json()["status_id"] == 7003
    assert client.get("/api/statuses/7003").json()["code"] == "SO-D"
    assert client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]["quantity_packed"] == 3
    package = client.get(f"/api/orders/{oid}/packages").json()["data"][0]
    assert package["tracking_number"] and package["quantity"] == 3.0


def test_trigger_repeat_raw_and_custom(fake_app):
    client.post("/trigger/inventory-transfer-received", json={"repeat": 2})
    assert len(fake_app) == 2
    client.post("/trigger/order-held", json={"raw_body": "{not json"})
    assert fake_app[-1]["body"] == "{not json"
    client.post("/trigger/custom/foo/bar", json={"overrides": {"x": 1}})
    assert fake_app[-1]["path"] == "/fulfillment/foo/bar"


def test_trigger_receiver_unreachable(monkeypatch):
    monkeypatch.setattr(webhooks, "make_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused")))))
    assert client.post("/trigger/order-dispatched").status_code == 502


def test_trigger_receiver_timeout_is_distinguished(monkeypatch):
    def boom(req):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(webhooks, "make_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    r = client.post("/trigger/order-dispatched")
    assert r.status_code == 504 and "still be processing" in r.json()["message"]


def test_statuses():
    statuses = client.get("/api/statuses").json()
    assert isinstance(statuses, list) and len(statuses) == 50
    assert client.get("/api/statuses/7032").json()["code"] == "CO-D"
    assert client.get("/api/statuses/1").status_code == 404


def test_partial_dispatch_keeps_packed_quantities(fake_app):
    oid = client.post("/api/orders", json={"reference": "ORDER-10", "order_lines": [{"product_code": "SKU-001", "quantity": 5}]}).json()["id"]
    line_id = client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]["id"]
    client.patch(f"/admin/orders/{oid}", json={"line_quantities": {str(line_id): 3}})

    r = client.post("/trigger/order-dispatched", json={"order_id": oid, "status_code": "SO-BO"})

    assert r.json()["payload"]["status_id"] == 7001
    line = client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]
    assert (line["quantity"], line["quantity_packed"]) == (5, 3)
    assert client.post("/trigger/order-dispatched", json={"status_code": "SO-NOPE"}).status_code == 400


def test_order_event_without_a_submitted_order_makes_a_stub(fake_app):
    r = client.post("/trigger/order-held", json={"overrides": {"imported_reference": "ORDER-00001"}})
    payload = r.json()["payload"]
    assert payload["imported_reference"] == "ORDER-00001"
    assert (payload["status_key"], payload["hold_reason_id"]) == ("held_orders", 304)
    assert client.get(f"/api/orders/{payload['id']}").json()["status_id"] == 7005


def test_transfer_complete_is_one_line(fake_app):
    payload = client.post("/trigger/inventory-transfer-complete").json()["payload"]
    assert payload["inventory_transfer_id"] == 100001 and payload["product_code"] == "SKU-001"
    assert "status_key" not in payload and payload["actual_receipt_date"]
    assert client.get("/api/inventory_transfers/100001").json()["status_id"] == 7014  # IT-C


def test_rework_completed_shape(fake_app):
    payload = client.post("/trigger/rework-completed").json()["payload"]
    assert list(payload) == ["id", "reference", "store_id", "date_created", "transaction_date",
                             "status_key", "status_id", "description_of_rework", "estimate"]
    assert (payload["status_key"], payload["description_of_rework"]) == ("rework_completed", "1000-50000001")


def test_returns():
    order = client.post("/api/orders", json={"reference": "ORDER-11", "store_id": 100, "order_lines": [
        {"product_code": "SKU-001", "quantity": 2, "price": 10}, {"product_code": "SKU-002", "quantity": 1}]}).json()
    ret = client.post("/admin/returns", json={"order_id": order["id"], "lines": [
        {"product_code": "SKU-001", "quantity": 1, "damaged": True}]}).json()

    listed = client.get("/api/returns", params={"store_id": 100}).json()
    assert listed["paging_info"]["total"] == 1
    header = listed["data"][0]
    assert (header["order_id"], header["order_imported_reference"]) == (order["id"], "ORDER-11")
    assert header["status_id"] == 7036  # RTN-RE
    lines = client.get(f"/api/returns/{ret['header']['id']}/lines").json()["data"]
    assert (lines[0]["product_code"], lines[0]["quantity"], lines[0]["price"], lines[0]["damaged"]) == ("SKU-001", 1, 10.0, True)
    assert client.get(f"/api/orders/{order['id']}/returns").json()["data"][0]["id"] == header["id"]
    assert client.get("/api/returns", params={"from_date": "2999-01-01"}).json()["data"] == []
    client.patch(f"/admin/returns/{header['id']}", json={"status_code": "RSPA", "completed": True})
    assert client.get(f"/api/returns/{header['id']}").json()["completed"] is True


def test_webhook_signature_and_token(fake_app, monkeypatch):
    from ffc_mock.config import settings
    monkeypatch.setattr(settings, "webhook_token", "tok")
    client.post("/trigger/inventory-transfer-received")
    sent = fake_app[0]
    assert sent["query"] == {"token": "tok"}
    # FFC's format: uppercase hex without each byte's leading zero.
    digest = hmac.new(settings.webhook_signing_key.encode(), sent["body"].encode(), hashlib.sha256).digest()
    expected = "".join(f"{byte:X}" for byte in digest)
    assert sent["headers"]["signature-hmac256"] == expected
    assert sent["headers"]["content-type"] == "application/json; charset=utf-8"


def test_part_ship_moves_the_shipped_part_to_a_new_order():
    """The shipped part becomes a new order with the same
    imported_reference; the rest stays on the original order, on back order."""
    created = client.post("/api/orders", json={
        "reference": "ORDER-99", "channel_id": 200, "store_id": 100,
        "order_lines": [{"product_code": "SKU-003", "quantity": 5}],
    }).json()
    line = client.get(f"/api/orders/{created['id']}/order_lines").json()["data"][0]

    part = client.post(f"/admin/orders/{created['id']}/part_ship",
                       json={"line_quantities": {str(line["id"]): 3}}).json()

    assert part["header"]["id"] != created["id"]
    assert part["header"]["imported_reference"] == "ORDER-99"
    assert part["header"]["reference"] != created["reference"]
    assert [ln["quantity"] for ln in part["lines"]] == [3]
    rest = client.get(f"/api/orders/{created['id']}/order_lines").json()["data"]
    assert [ln["quantity"] for ln in rest] == [2]
    found = client.get("/api/orders", params={"search_term": "ORDER-9"}).json()["data"]
    assert {o["id"] for o in found} == {created["id"], part["header"]["id"]}


# ---- web page (/ui) -----------------------------------------------------------

def _ui_order(qty=5):
    order = client.post("/api/orders", json={"reference": "TEST-1", "channel_id": 201, "store_id": 100,
                                             "order_lines": [{"product_code": "SKU-001", "quantity": qty}]}).json()
    return order["id"], client.get(f"/api/orders/{order['id']}/order_lines").json()["data"][0]["id"]


def test_ui_lists_the_submitted_orders():
    oid, _ = _ui_order()
    page = client.get("/ui")
    assert page.status_code == 200
    assert "TEST-1" in page.text and f"/ui/orders/{oid}" in page.text
    detail = client.get(f"/ui/orders/{oid}")
    assert "SKU-001" in detail.text and "SO-OP" in detail.text


def test_ui_dispatch_ships_the_quantities_entered(fake_app):
    oid, line_id = _ui_order(5)

    r = client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{line_id}": "3", "send": "1"}, follow_redirects=False)

    assert r.status_code == 303
    line = client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]
    assert (line["quantity"], line["quantity_packed"]) == (5, 3)
    assert client.get(f"/api/orders/{oid}").json()["status_id"] == 7003  # SO-D
    assert fake_app[0]["path"] == "/fulfillment/order/dispatched"
    assert '"id":%d' % oid in fake_app[0]["body"]
    assert "the receiver answered 200" in client.get(r.headers["location"]).text


def test_ui_part_ship_makes_a_new_order_and_leaves_the_rest_on_back_order(fake_app):
    oid, line_id = _ui_order(5)

    r = client.post(f"/ui/orders/{oid}/part_ship", data={f"qty_{line_id}": "2", "send": "1"}, follow_redirects=False)

    part_id = int(r.headers["location"].split("/ui/orders/")[1].split("?")[0])
    assert part_id != oid
    assert client.get(f"/api/orders/{oid}").json()["status_id"] == 7001  # SO-BO
    assert client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]["quantity"] == 3
    assert client.get(f"/api/orders/{part_id}/order_lines").json()["data"][0]["quantity_packed"] == 2
    assert '"id":%d' % part_id in fake_app[0]["body"]


def test_ui_part_ship_can_report_more_than_ordered(fake_app):
    oid, line_id = _ui_order(3)

    r = client.post(f"/ui/orders/{oid}/part_ship", data={f"qty_{line_id}": "5", f"batch_{line_id}": "LOT-P"},
                    follow_redirects=False)

    part_id = int(r.headers["location"].split("/ui/orders/")[1].split("?")[0])
    line = client.get(f"/api/orders/{part_id}/order_lines").json()["data"][0]
    assert (line["quantity"], line["quantity_packed"]) == (3, 5)
    batches = client.get(f"/api/order_lines/{line['id']}/order_line_product_batches").json()
    assert [(b["batch_reference"], b["batch_quantity"]) for b in batches] == [("LOT-P", 5)]
    assert client.get(f"/api/orders/{oid}/order_lines").json()["data"] == []


def test_ui_refuses_an_expiry_without_a_batch(fake_app):
    oid, line_id = _ui_order(3)

    r = client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{line_id}": "3", f"expiry_{line_id}": "2027-05-01"})

    assert r.status_code == 400
    assert r.headers["content-type"].startswith("text/html")
    assert "without a batch" in r.text and "Back to the form" in r.text and f"/ui/orders/{oid}" in r.text
    assert client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]["quantity_packed"] == 0


def test_ui_packs_into_the_packages_asked_for(fake_app):
    oid, line_id = _ui_order(5)

    client.post(f"/ui/orders/{oid}/dispatch",
                data={f"qty_{line_id}": "5", "packages": "2", "no_first_tracking": "1", "send": "1"})

    packages = client.get(f"/api/orders/{oid}/packages").json()["data"]
    assert [p["quantity"] for p in packages] == [3.0, 2.0]
    assert [p["tracking_number"] for p in packages] == [None, f"MOCK-TRK-{oid}-2"]
    page = client.get(f"/ui/orders/{oid}").text
    assert "no tracking number yet" in page and "one package per box" in page


def test_ui_part_ship_packs_the_part(fake_app):
    oid, line_id = _ui_order(5)

    r = client.post(f"/ui/orders/{oid}/part_ship", data={f"qty_{line_id}": "3", "packages": "3"},
                    follow_redirects=False)

    part_id = int(r.headers["location"].split("/ui/orders/")[1].split("?")[0])
    packages = client.get(f"/api/orders/{part_id}/packages").json()["data"]
    assert [(p["quantity"], p["tracking_number"]) for p in packages] == [
        (1.0, f"MOCK-TRK-{part_id}-{n}") for n in (1, 2, 3)]
    assert client.get(f"/api/orders/{oid}/packages").json()["data"] == []


def test_ui_dispatch_has_one_package_by_default(fake_app):
    oid, line_id = _ui_order(2)

    client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{line_id}": "2"})

    packages = client.get(f"/api/orders/{oid}/packages").json()["data"]
    assert [(p["quantity"], p["tracking_number"]) for p in packages] == [(2.0, f"MOCK-TRK-{oid}")]


def test_ui_dispatch_lists_the_batch_entered(fake_app):
    oid, line_id = _ui_order(3)

    client.post(f"/ui/orders/{oid}/dispatch",
                data={f"qty_{line_id}": "3", f"batch_{line_id}": " LOT-X ", f"expiry_{line_id}": "2027-05-01"})

    batches = client.get(f"/api/order_lines/{line_id}/order_line_product_batches").json()
    assert [(b["batch_reference"], b["batch_quantity"], b["expiry_date"], b["order_line_id"]) for b in batches] == [
        ("LOT-X", 3, "2027-05-01T00:00:00", line_id)]
    page = client.get(f"/ui/orders/{oid}").text
    assert "value='LOT-X'" in page and "value='2027-05-01'" in page

    client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{line_id}": "3", f"batch_{line_id}": ""})
    assert client.get(f"/api/order_lines/{line_id}/order_line_product_batches").json() == []


def test_ui_part_ship_lists_the_batch_on_the_part(fake_app):
    oid, line_id = _ui_order(5)

    r = client.post(f"/ui/orders/{oid}/part_ship", data={f"qty_{line_id}": "2", f"batch_{line_id}": "LOT-P"},
                    follow_redirects=False)

    part_id = int(r.headers["location"].split("/ui/orders/")[1].split("?")[0])
    part_line = client.get(f"/api/orders/{part_id}/order_lines").json()["data"][0]["id"]
    batches = client.get(f"/api/order_lines/{part_line}/order_line_product_batches").json()
    assert [(b["batch_reference"], b["batch_quantity"]) for b in batches] == [("LOT-P", 2)]
    assert batches[0]["expiry_date"].endswith("T00:00:00")


def test_ui_ships_a_line_from_two_batches(fake_app):
    oid, line_id = _ui_order(3)

    client.post(f"/ui/orders/{oid}/dispatch", data={
        f"qty_{line_id}": "3", f"batch_{line_id}": "LOT-A:2:2027-05-01, LOT-B", f"expiry_{line_id}": "2028-01-31"})

    batches = client.get(f"/api/order_lines/{line_id}/order_line_product_batches").json()
    assert [(b["batch_reference"], b["batch_quantity"], b["expiry_date"]) for b in batches] == [
        ("LOT-A", 2, "2027-05-01T00:00:00"), ("LOT-B", 1, "2028-01-31T00:00:00")]
    page = client.get(f"/ui/orders/{oid}").text
    assert "value='LOT-A:2:2027-05-01, LOT-B:1:2028-01-31'" in page
    assert "How to fill in" in page and "<code>LOT-A:2, LOT-B:1</code>" in page


def test_ui_asks_for_quantities_when_batches_are_several(fake_app):
    oid, line_id = _ui_order(3)

    for text in ("LOT-A, LOT-B", "LOT-A:two", "LOT-A:1:soon", "LOT-A:1:2027-01-01:x"):
        r = client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{line_id}": "3", f"batch_{line_id}": text})
        assert r.status_code == 400, text
    assert fake_app == []


def test_ui_adds_a_line_at_ffc_without_a_webhook(fake_app):
    oid, _line_id = _ui_order(2)

    r = client.post(f"/ui/orders/{oid}/add_line", data={"code": " EXTRA-001 ", "quantity": "4"}, follow_redirects=False)

    assert r.status_code == 303
    lines = client.get(f"/api/orders/{oid}/order_lines").json()["data"]
    assert [(ln["product_code"], ln["quantity"]) for ln in lines] == [("SKU-001", 2), ("EXTRA-001", 4)]
    assert "edited_at_ffc" not in lines[1]
    assert client.get(f"/api/orders/{oid}").json()["quantity"] == 6.0
    assert fake_app == []
    page = client.get(f"/ui/orders/{oid}").text
    assert "added at FFC" in page and "line added at FFC: EXTRA-001 × 4" in page

    # Shipped as it now is: the added line goes too.
    client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{ln['id']}": str(ln["quantity"]) for ln in lines})
    packed = client.get(f"/api/orders/{oid}/order_lines").json()["data"]
    assert [ln["quantity_packed"] for ln in packed] == [2, 4]


def test_ui_replaces_a_product_at_ffc(fake_app):
    oid, line_id = _ui_order(3)

    client.post(f"/ui/orders/{oid}/replace_product", data={"line": str(line_id), "code": "SKU-002"})

    line = client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]
    assert (line["id"], line["product_code"], line["quantity"]) == (line_id, "SKU-002", 3)
    assert line["product_id"] == client.get(f"/api/orders/{oid}/order_lines").json()["data"][0]["product_id"] != 0
    assert fake_app == []
    assert "replaced SKU-001 at FFC" in client.get(f"/ui/orders/{oid}").text


def test_ui_cancels_a_line_at_ffc_and_the_api_drops_it(fake_app):
    oid, line_id = _ui_order(2)
    client.post(f"/ui/orders/{oid}/add_line", data={"code": "EXTRA-001", "quantity": "4"})
    lines = client.get(f"/api/orders/{oid}/order_lines").json()["data"]

    r = client.post(f"/ui/orders/{oid}/cancel_line", data={"line": str(line_id)}, follow_redirects=False)

    assert r.status_code == 303
    left = client.get(f"/api/orders/{oid}/order_lines").json()["data"]
    assert [(ln["id"], ln["product_code"]) for ln in left] == [(lines[1]["id"], "EXTRA-001")]
    assert client.get(f"/api/orders/{oid}").json()["quantity"] == 4.0
    assert fake_app == []
    assert "line cancelled at FFC: SKU-001 × 2" in client.get(f"/ui/orders/{oid}").text

    # The only line left: the order is cancelled instead, not the line.
    r = client.post(f"/ui/orders/{oid}/cancel_line", data={"line": str(lines[1]["id"])})
    assert "only line" in r.text
    assert len(client.get(f"/api/orders/{oid}/order_lines").json()["data"]) == 1


def test_ui_cant_change_an_order_ffc_dispatched(fake_app):
    oid, line_id = _ui_order(1)
    client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{line_id}": "1"})

    r = client.post(f"/ui/orders/{oid}/add_line", data={"code": "EXTRA-001", "quantity": "1"})

    assert "can't change an order it has dispatched" in r.text
    assert len(client.get(f"/api/orders/{oid}/order_lines").json()["data"]) == 1
    open_order, _ = _ui_order(1)
    assert client.post(f"/ui/orders/{open_order}/add_line", data={"code": "", "quantity": "1"}).status_code == 400


def test_ui_refuses_an_expiry_that_is_not_a_date(fake_app):
    oid, line_id = _ui_order(1)

    r = client.post(f"/ui/orders/{oid}/dispatch",
                    data={f"qty_{line_id}": "1", f"batch_{line_id}": "LOT-X", f"expiry_{line_id}": "soon"})

    assert r.status_code == 400
    assert fake_app == []


def test_ui_without_the_webhook_only_changes_the_status(fake_app):
    oid, _ = _ui_order()

    client.post(f"/ui/orders/{oid}/cancel", data={}, follow_redirects=False)

    status_id = client.get(f"/api/orders/{oid}").json()["status_id"]
    assert client.get(f"/api/statuses/{status_id}").json()["code"] == "SO-C"
    assert fake_app == []


def test_ui_asks_for_the_admin_token(monkeypatch):
    from ffc_mock.config import settings
    monkeypatch.setattr(settings, "admin_token", "tok")
    assert client.get("/ui").status_code == 401
    assert client.get("/ui", auth=("anyone", "nope")).status_code == 401
    assert client.get("/ui", auth=("anyone", "tok")).status_code == 200


def test_ui_changes_tell_the_page_to_refresh(fake_app):
    before = client.get("/ui/changes").json()["version"]
    oid, line_id = _ui_order()
    after_order = client.get("/ui/changes").json()["version"]
    assert after_order != before

    client.post(f"/ui/orders/{oid}/dispatch", data={f"qty_{line_id}": "5", "send": "1"})

    assert client.get("/ui/changes").json()["version"] != after_order
    page = client.get(f"/ui/orders/{oid}").text
    assert "History" in page and "HTTP 200" in page
    assert "packed and shipped the order" in page  # what SO-D means at FFC
    assert "HTTP 200" in client.get("/ui").text
