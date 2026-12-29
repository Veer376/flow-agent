#!/usr/bin/env python3
"""System routes for Flow Agent.

Paired Chrome extension, model listing, credits,
token refresh, and health/liveness endpoints.
"""

import time
import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends, Header, WebSocket, Request, Response
from flow_server.pairing import api_proof, pair

from flow_server import state
from flow_server.state import verify_api_key, get_active_bridge

# Setup logging (format configured centrally in flow_engine/__init__.py, imported above)
log = logging.getLogger("flow_engine.openai_api")

router = APIRouter()


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    bridge = state.get_bridge()
    if not bridge or not await pair(websocket):
        try:
            await websocket.close(code=1008)
        except RuntimeError:
            pass
        return
    await bridge.handle_fastapi_ws(websocket)


# OpenAI Endpoints

@router.get("/v1/models", dependencies=[Depends(verify_api_key)])
async def list_models():
    """List available Google Flow models (OpenAI format)."""
    return {
        "object": "list",
        "data": [
            {"id": "harbor_seal", "object": "model", "created": int(time.time()), "owned_by": "google"},
            {"id": "narwhal", "object": "model", "created": int(time.time()), "owned_by": "google"},
            {"id": "gem_pix_2", "object": "model", "created": int(time.time()), "owned_by": "google"},
            {"id": "beluga", "object": "model", "created": int(time.time()), "owned_by": "google"},
        ]
    }


@router.get("/v1/credits", dependencies=[Depends(verify_api_key)])
async def get_flow_credits(x_client_id: Optional[str] = Header(None, alias="X-Client-Id")):
    """Credits for connected Chrome clients.

    - With an X-Client-Id header: returns just that client's credits.
    - Without it: queries every connected client and returns per-client
      breakdown plus the cumulative pool across all browsers.
    """
    active_bridge = await get_active_bridge()

    # Specific client requested → return only that one.
    if x_client_id:
        try:
            res = await active_bridge.api_request(
                "/v1/credits", body=None, captcha_action=None, method="GET",
                client_id=x_client_id,
            )
            return res
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    # Otherwise fan out across all connected clients.
    client_ids = active_bridge.connected_client_ids()
    if not client_ids:
        raise HTTPException(status_code=503, detail="No extensions connected")

    async def _one(cid):
        try:
            res = await active_bridge.api_request(
                "/v1/credits", body=None, captcha_action=None, method="GET",
                client_id=cid,
            )
            data = res.get("data", {}) if isinstance(res, dict) else {}
            if res.get("status") != 200 or not isinstance(data, dict) or "credits" not in data:
                return {"client_id": cid, "credits": None, "ok": False,
                        "error": res.get("error", "Invalid credit response")}
            return {
                "client_id": cid,
                "credits": int(data.get("credits", 0)),
                "tier": data.get("userPaygateTier"),
                "sku": data.get("sku"),
                "ok": res.get("status") == 200,
            }
        except Exception as e:
            return {"client_id": cid, "credits": None, "ok": False, "error": str(e)}

    clients = await asyncio.gather(*[_one(cid) for cid in client_ids])
    total = sum(c["credits"] for c in clients if c.get("ok"))
    return {
        "total_credits": total if any(c.get("ok") for c in clients) else None,
        "client_count": len(clients),
        "clients": clients,
    }


@router.post("/v1/refresh-tokens", dependencies=[Depends(verify_api_key)])
async def refresh_tokens(x_client_id: Optional[str] = Header(None, alias="X-Client-Id")):
    """Ask token-less clients to open/refresh their Flow tab so a token gets
    captured. With X-Client-Id only that client is nudged; without it, every
    connected client that currently has no token is nudged."""
    # Do not use get_active_bridge() here. That helper intentionally requires a
    # healthy bridge *with a Flow token*, but this endpoint exists specifically
    # to recover the token-missing state. Requiring a token before requesting a
    # token refresh creates a circular dependency and produces the misleading
    # "extension is not connected" error while the extension is actually online.
    active_bridge = state.get_bridge()
    if not active_bridge:
        raise HTTPException(status_code=503, detail="Extension bridge is not initialized")
    if not active_bridge.is_extension_connected():
        raise HTTPException(
            status_code=503,
            detail="Google Flow extension is not connected. Open Google Flow in Chrome.",
        )

    if x_client_id:
        targets = [x_client_id]
    else:
        targets = [cid for cid in active_bridge.connected_client_ids()
                   if not active_bridge.client_has_flow_key(cid)]

    if not targets:
        return {"nudged": 0, "clients": [], "detail": "All connected clients already have tokens"}

    async def _nudge(cid):
        try:
            ok = await active_bridge._force_refresh_client(cid)
            return {"client_id": cid, "ok": bool(ok),
                    "error": active_bridge._auth_errors.get(cid)}
        except Exception as e:
            return {"client_id": cid, "ok": False, "error": str(e)}

    results = await asyncio.gather(*[_nudge(cid) for cid in targets])
    return {"nudged": len(results), "clients": results}


@router.get("/")
async def root():
    return {"status": "running", "service": "Flow Agent API"}


# Health Check
@router.get("/health")
async def health(request: Request, response: Response):
    proof = api_proof(request.headers.get("x-flow-challenge"))
    if proof:
        response.headers["X-Flow-Proof"] = proof
    bridge = state.get_bridge()
    if not bridge:
        return {"status": "starting", "connected": False, "transport": "none"}
    return {
        "status": "healthy" if await bridge.health_check() else "unauthorized_or_disconnected",
        "extension_connected": bridge.is_extension_connected(),
        "has_flow_key": bridge.has_flow_key(),
        "transport": bridge.active_transport(),
    }
