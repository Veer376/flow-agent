"""Serve the local Flow API and the Chrome extension on one loopback listener."""

import os
import re

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from flow_server.routes import chat, generation, media, system
from flow_server.state import bind_submission_account, lifespan


_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.IGNORECASE | re.ASCII)
_EXTENSION = re.compile(r"chrome-extension://([a-p]{32})")
_EXTENSION_PATHS = {"/ws", "/health"}


def _allowed(scope: Scope) -> bool:
    # Check both the socket peer and Host. A website can resolve its own host
    # to a loopback address, and CORS does not guard WebSocket connections.
    peer = scope.get("client")
    if not peer or peer[0] not in {"127.0.0.1", "::1"}:
        return False
    headers = Headers(scope=scope)
    hosts = headers.getlist("host")
    if len(hosts) != 1 or not _HOST.fullmatch(hosts[0]):
        return False

    path = scope["path"]
    origins = headers.getlist("origin")
    if origins:
        if len(origins) != 1 or path not in _EXTENSION_PATHS:
            return False
        extension = _EXTENSION.fullmatch(origins[0])
        pinned = os.environ.get("FLOW_EXTENSION_ID")
        return bool(extension and (not pinned or extension[1] == pinned))

    if scope["type"] == "websocket":
        return False
    return headers.get("sec-fetch-site") not in {"cross-site", "same-site"}


class LoopbackOnly:
    """Reject requests before dispatch, including cross-site form submissions."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        if not _allowed(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await JSONResponse({"detail": "Local access only."}, status_code=403)(scope, receive, send)
            return

        async def private_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
                headers["Cross-Origin-Resource-Policy"] = "same-origin"
            await send(message)

        await self.app(scope, receive, private_response)


app = FastAPI(
    title="Flow Agent",
    description="Local API for the signed-in Google Flow account.",
    version="2.0.6",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)
app.add_middleware(LoopbackOnly)
app.include_router(system.router)
for router in (generation.router, chat.router, media.router):
    app.include_router(router, dependencies=[Depends(bind_submission_account)])
