import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import api
from .admin import admin, trigger
from .config import settings
from .failures import apply_failure
from .state import now_iso, state
from .ui import error_page, ui

app = FastAPI(
    title="FulfilmentCrowd mock server",
    description="Unofficial stand-in for the FulfilmentCrowd API, for testing integrations.",
)

# Everything outside this list is "FFC surface": API-key checked, logged, failure-injectable.
CONTROL_PREFIXES = ("/admin", "/trigger", "/ui", "/docs", "/redoc", "/openapi.json")


@app.exception_handler(HTTPException)
async def http_exc(request: Request, exc: HTTPException):
    # The web page's forms get a page back, not FFC's JSON (the login keeps
    # its challenge).
    if request.url.path.startswith("/ui") and exc.status_code != 401 and not isinstance(exc.detail, dict):
        return error_page(request.url.path, str(exc.detail), exc.status_code)
    detail = exc.detail if isinstance(exc.detail, dict) else {"message": exc.detail}
    return JSONResponse(detail, status_code=exc.status_code, headers=exc.headers)


@app.middleware("http")
async def ffc_gate(request: Request, call_next):
    path = request.url.path
    if path.startswith(CONTROL_PREFIXES):
        return await call_next(request)

    raw = await request.body()
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        body = raw[:2000].decode("utf-8", "replace")
    entry = {
        "at": now_iso(), "method": request.method, "path": path, "query": dict(request.query_params),
        "has_api_key": bool(request.headers.get("fulfilmentcrowd-api-key")), "body": body,
    }
    state.requests.append(entry)

    if settings.api_key and request.headers.get("fulfilmentcrowd-api-key") != settings.api_key:
        entry["status"], entry["injected"] = 401, "bad_api_key"
        return JSONResponse({"message": "Invalid API key"}, status_code=401)

    rule = state.match_failure(request.method, path)
    if rule:
        entry["injected"] = f"{rule['mode']}:{rule['id']}"
        resp = await apply_failure(rule)
        if resp is not None:
            entry["status"] = resp.status_code
            return resp

    resp = await call_next(request)
    entry["status"] = resp.status_code
    return resp


app.include_router(api.router)
for _path in settings.order_submit_paths:
    app.add_api_route(_path, api.list_orders, methods=["GET"], tags=["ffc"], name=f"check_connection {_path}")
    app.add_api_route(_path, api.submit_order, methods=["POST"], tags=["ffc"], name=f"submit_order {_path}")
app.include_router(admin)
app.include_router(trigger)
app.include_router(ui)
