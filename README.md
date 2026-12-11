# ffc-mock-server

A mock of the [FulfilmentCrowd](https://www.fulfilmentcrowd.dev/) (FFC) API, for developing and
testing an integration without a sandbox account. It answers the REST calls, keeps state, fails on
demand and sends signed webhooks to your application.

> Unofficial project, not affiliated with or endorsed by FulfilmentCrowd. All sample data is made up. This is only help tool - make sure data structures ore same.

<p>
  <a href="docs/ui-orders.png"><img src="docs/ui-orders.png" width="49%" align="top" alt="Order list in the web page"></a>
  <a href="docs/ui-order.png"><img src="docs/ui-order.png" width="49%" align="top" alt="Order page: packages, batches and ship buttons"></a>
</p>

## Features

- **REST API:** orders, order lines, packages, batches, stock levels, inventory transfers, returns, statuses.
- **Web page (`/ui`):** play the warehouse by hand: dispatch, part-ship, hold, cancel, edit an order.
- **Webhooks:** send any FFC event on demand, repeated or deliberately malformed.
- **Failure injection:** error codes, broken JSON, empty answers, timeouts, slow responses.

## Quick start

Tested with Python 3.12.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
WEBHOOK_BASE_URL=http://localhost:8000 .venv/bin/uvicorn ffc_mock.main:app --port 8099
```

Then open <http://localhost:8099/ui> or the interactive docs at <http://localhost:8099/docs>, and
submit an order:

```bash
curl -X POST localhost:8099/api/orders -H 'content-type: application/json' \
  -d '{"reference":"ORDER-1","store_id":100,"order_lines":[{"product_code":"SKU-001","quantity":2}]}'
```

To use it from your integration, set its FFC base URL to the mock. Any API key is accepted unless
`FFC_API_KEY` is set. Webhooks go to `WEBHOOK_BASE_URL` + `/fulfillment/<group>/<action>`,
e.g. `/fulfillment/order/dispatched`.

## Configuration

| Variable | Purpose |
|---|---|
| `WEBHOOK_BASE_URL` | Where webhooks are sent (default `http://localhost:8000`) |
| `WEBHOOK_SIGNING_KEY` | Key for the `Signature-Hmac256` header (default `mock-signing-key`) |
| `WEBHOOK_TOKEN` | If set, added as `?token=` to every webhook URL |
| `WEBHOOK_TIMEOUT` | Seconds to wait for the receiver (default 20) |
| `FFC_API_KEY` | If set, the `fulfilmentcrowd-api-key` header must match, else 401 |
| `MOCK_ADMIN_TOKEN` | If set, protects `/admin` and `/trigger` (header `x-admin-token`) and `/ui` (browser login, token as password) |
| `ORDER_SUBMIT_PATHS` | Paths accepting order `POST` and the connection-check `GET` (default `/api/orders,/`) |
| `FFC_MOCK_SEED` | JSON file merged over the built-in seed data on start and reset |

**Set `MOCK_ADMIN_TOKEN` whenever the mock is reachable from outside** (a tunnel or a server):
otherwise anyone can change its state and make it send requests.

State lives in memory: run a single process; a restart clears it.

## API

| Method and path | Notes |
|---|---|
| `POST /api/orders` | Answers the created order |
| `GET /api/orders` | `search_term`, `offset`, `limit` |
| `GET /api/orders/{id}` and `/packages`, `/order_lines`, `/returns` | |
| `GET /api/order_lines/{id}/order_line_product_batches` | |
| `GET /api/products/{id}/stock_at_store`, `/stock_by_batch` | |
| `GET /api/stores/{id}/store_product_stock_levels` | |
| `GET /api/inventory_transfers/{id}` and `/lines` | `include_batch_information` |
| `GET /api/returns` and `/{id}`, `/{id}/lines` | |
| `GET /api/statuses` and `/{id}`, `GET /api/return_reasons` | |

Lists page with `offset`/`limit` (max 100) and answer `{"data": [...], "paging_info": {...}}`.

**Seed data:** stores `100` (main) and `101` (quarantine), products `SKU-001`..`SKU-003`
(ids 1001-1003), batches `LOT-A`, `LOT-B`, `LOT-C` (store 100) and `LOT-Q` (store 101), and inbound
transfer `100001` (3 lines, 100 units).

## Web page

`/ui` lists the submitted orders. On an order's page you enter a quantity to ship, a batch and an
expiry per line and a number of packages, then pick what the warehouse does:

- **Dispatch** with these quantities, also less or more than ordered;
- **Part-ship:** the shipped part becomes a new order with the same reference, the rest stays on
  back order;
- **Accept, hold, cancel**;
- **Add a line**, **replace a product** or **cancel a line** (no webhook, the change ships with the
  next dispatch; a cancelled line disappears from the order's lines, as at FFC).

Each action sends the matching webhook unless you untick it (a lost webhook). The page keeps a
history per order with your application's answers and refreshes when orders change.

## Webhooks

`GET /trigger/` lists the events; `POST /trigger/{event}` sends one. Optional body fields:
`order_id`, `transfer_id`, `status_code`, `overrides`, `path`, `base_url`, `raw_body`, `headers`,
`repeat`, `sync_state`.

```bash
H=(-H 'content-type: application/json' -H 'x-admin-token: changeme')   # bash and zsh

curl "${H[@]}" -X POST localhost:8099/trigger/order-dispatched                  # latest order
curl "${H[@]}" -X POST localhost:8099/trigger/inventory-transfer-received -d '{"repeat":2}'
curl "${H[@]}" -X POST localhost:8099/trigger/order-held -d '{"raw_body":"{not json"}'
curl "${H[@]}" -X POST localhost:8099/trigger/custom/some/new/path             # /fulfillment/some/new/path
```

Payloads are flat JSON: no event name, no order lines, and a `status_id`/`status_key` instead of a
status code (look it up with `GET /api/statuses/{id}`). Headers: `Content-Type: application/json;
charset=utf-8`, `Request-Id` and `Signature-Hmac256`: HMAC-SHA256 of the raw body, as uppercase hex
**without each byte's leading zero** (`0x0A` is written `A`).

## Controlling state

```bash
# empty a batch
curl "${H[@]}" -X PUT localhost:8099/admin/batches -d '[{"product_id":1001,"stock_store_id":100,"batch_reference":"LOT-A","free_stock":0}]'
# stock for the same product in another store
curl "${H[@]}" -X PUT localhost:8099/admin/stock -d '[{"product_id":1001,"stock_store_id":999,"available_stock":7}]'
# remove a product from every stock endpoint
curl "${H[@]}" -X DELETE localhost:8099/admin/products/1002/stock
# bare list or {"data": [...]}
curl "${H[@]}" -X PATCH localhost:8099/admin/options -d '{"stock_by_batch_wrapped":true}'
# packed quantity and status of an order
curl "${H[@]}" -X PATCH localhost:8099/admin/orders/<order id> -d '{"line_quantities":{"<line id>":1},"status_code":"SO-BO"}'
# a customer return
curl "${H[@]}" -X POST localhost:8099/admin/returns -d '{"order_id":<order id>}'
# what was sent to the mock, and start over
curl "${H[@]}" localhost:8099/admin/requests
curl "${H[@]}" -X POST localhost:8099/admin/reset
```

`GET`/`PUT /admin/state` reads or replaces everything.

## Failure injection

```bash
# 404 once, then recover
curl "${H[@]}" -X POST localhost:8099/admin/failures -d '{"path":"/api/products/*/stock_by_batch","mode":"status","status_code":404,"times":1}'
```

Modes: `status` (any code and body), `malformed_json`, `html`, `empty`, `timeout` (waits
`delay_seconds`, default 60, then 504) and `slow` (waits, then answers normally). `path` is a glob,
`method` is optional, and `times` removes the rule after that many hits. List and delete rules with
`GET`/`DELETE /admin/failures[/{id}]`.

If your HTTP client retries 429 and 5xx, a rule with `times: 2` tests retry-then-recover; use a 4xx
to reach your plain error handling.

## Accuracy

This is a best-effort imitation based on the public API spec. Some details are guesses, among them
several `status_key` values, product and rework-created events, returns and return reasons. All ids,
including status ids, are made up: match on status **codes**. Check against the real API before
relying on a behaviour.

## Tests

```bash
.venv/bin/python -m pytest
```
