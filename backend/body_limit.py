"""Request size limits, enforced while the body arrives.

A check inside a route comes too late: Starlette has already spooled the
whole multipart upload to disk before the route runs (and any form route,
even /api/auth/register, would accept a file part). This middleware answers
413 as soon as the declared Content-Length, or the bytes actually received
(chunked uploads declare none), pass the limit for the path.
"""
from typing import Callable, Optional, Tuple

from starlette.responses import JSONResponse

MB = 1024 * 1024

# (limit in bytes, message for the 413) for a request path.
LimitFor = Callable[[str], Tuple[int, str]]


def _declared_length(scope) -> Optional[int]:
    for name, value in scope.get("headers") or ():
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class BodySizeLimit:
    """Pure ASGI middleware: refuse request bodies larger than limit_for(path)."""

    def __init__(self, app, limit_for: LimitFor):
        self.app = app
        self.limit_for = limit_for

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit, message = self.limit_for(scope["path"])
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            # Answer before reading anything: the body is never received.
            await JSONResponse({"detail": message}, status_code=413)(scope, receive, send)
            return

        received = 0
        too_large = False
        started = False

        async def limited_receive():
            nonlocal received, too_large
            if too_large:
                return {"type": "http.disconnect"}
            msg = await receive()
            if msg["type"] == "http.request":
                received += len(msg.get("body", b""))
                if received > limit:
                    # Look like a client that went away: body parsing stops
                    # and the route never runs. (Raising here does not work:
                    # @app.middleware layers wrap receive in a task group, and
                    # FastAPI reports the wrapped error as a 400.)
                    too_large = True
                    return {"type": "http.disconnect"}
            return msg

        async def guarded_send(msg):
            nonlocal started
            if too_large:
                return  # the app's answer to a cut-off body is replaced below
            started = True
            await send(msg)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not too_large:
                raise
        if too_large and not started:
            await JSONResponse({"detail": message}, status_code=413)(scope, receive, send)
