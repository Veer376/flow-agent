"""Authenticate both ends of the local connector before sharing account or job data."""

import asyncio
import hmac
import os
import re
import secrets

from fastapi import WebSocket, WebSocketDisconnect


def _mac(key, text):
    return hmac.digest(key.encode("ascii"), text.encode("ascii"), "sha256").hex()


def api_proof(challenge):
    """Let a managed client verify the listener on its open HTTP connection."""
    key = os.environ.get("SERVER_API_KEY", "")
    if key and key.isascii() and challenge and re.fullmatch("[a-f0-9]{64}", challenge):
        return _mac(key, f"flow-takes/api/{challenge}")
    return None


async def pair(socket: WebSocket) -> bool:
    """Exchange fresh challenges on this socket. The pairing key never crosses it."""
    key = os.environ.get("FLOW_PAIRING_KEY", "")
    if not re.fullmatch("[a-f0-9]{64}", key):
        return False
    try:
        hello = await asyncio.wait_for(socket.receive_text(), timeout=5)
        if not re.fullmatch("[a-f0-9]{64}", hello):
            return False
        challenge = secrets.token_hex(32)
        context = f"{hello}/{challenge}"
        await socket.send_json({"challenge": challenge, "proof": _mac(key, f"flow-takes/server/{context}")})
        response = await asyncio.wait_for(socket.receive_text(), timeout=5)
        expected = _mac(key, f"flow-takes/extension/{context}")
        if not hmac.compare_digest(response.encode("utf-8"), expected.encode("ascii")):
            return False
        await socket.send_json({"type": "paired"})
        return True
    except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError, ValueError, KeyError):
        return False
