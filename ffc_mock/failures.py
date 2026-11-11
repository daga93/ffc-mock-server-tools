"""Failure injection: turn a matched rule into a misbehaving response."""
import asyncio
from typing import Optional

from fastapi.responses import JSONResponse, Response

MODES = ("status", "malformed_json", "html", "empty", "timeout", "slow")


async def apply_failure(rule: dict) -> Optional[Response]:
    """Return the response to send, or None to let the request proceed (slow mode)."""
    mode = rule.get("mode", "status")
    delay = float(rule.get("delay_seconds") or 0)
    headers = rule.get("headers") or {}

    if mode == "slow":
        await asyncio.sleep(delay)
        return None
    if mode == "timeout":
        # Outlast the client's timeout (60s by default), then give up with a 504.
        await asyncio.sleep(delay or 60)
        return JSONResponse({"message": "Gateway Timeout"}, status_code=504, headers=headers)
    if mode == "malformed_json":
        return Response('{"data": [{"id": 1, ', status_code=rule.get("status_code") or 200,
                        media_type="application/json", headers=headers)
    if mode == "html":
        return Response("<html><body>Bad Gateway</body></html>",
                        status_code=rule.get("status_code") or 200, media_type="text/html", headers=headers)
    if mode == "empty":
        return Response(b"", status_code=rule.get("status_code") or 200, headers=headers)

    code = rule.get("status_code") or 500
    body = rule.get("body")
    if body is None:
        body = {"message": f"Mock FFC injected failure ({code})"}
    return JSONResponse(body, status_code=code, headers=headers)
