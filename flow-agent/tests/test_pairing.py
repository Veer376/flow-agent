"""Exercise the actual ASGI handshake, command dispatch and recovery in memory."""

import hmac
import re
from contextlib import contextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flow_server import state
from flow_server.app import app

PAIR_KEY = "ab" * 32
API_KEY = "local-api"
ORIGIN = {"Origin": "chrome-extension://" + "a" * 32}
WS = "ws://127.0.0.1:51338/ws"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("SERVER_API_KEY", API_KEY)
    monkeypatch.setenv("FLOW_PAIRING_KEY", PAIR_KEY)
    monkeypatch.setenv("FLOW_EXTENSION_ID", "a" * 32)
    with TestClient(app, base_url="http://127.0.0.1:51338", client=("127.0.0.1", 51115)) as session:
        yield session


def proof(key, text):
    # Match the wire contract independently of the server implementation.
    return hmac.digest(key.encode("ascii"), text.encode("ascii"), "sha256").hex()


def handshake(ws):
    hello = "01" * 32
    ws.send_text(hello)
    reply = ws.receive_json()
    assert set(reply) == {"challenge", "proof"}
    assert re.fullmatch("[0-9a-f]{64}", reply["challenge"])
    context = f"{hello}/{reply['challenge']}"
    assert reply["proof"] == proof(PAIR_KEY, f"flow-takes/server/{context}")
    return proof(PAIR_KEY, f"flow-takes/extension/{context}")


def ping(ws):
    ws.send_json({"type": "ping"})
    assert ws.receive_json() == {"type": "pong"}


def acknowledge(ws, response):
    ws.send_json(response)
    assert ws.receive_json() == {"type": "ack", "id": response["id"]}


def assert_rejected(ws):
    with pytest.raises(WebSocketDisconnect) as blocked:
        ws.receive_json()
    assert blocked.value.code == 1008


@contextmanager
def paired(client):
    with client.websocket_connect(WS, headers=ORIGIN) as ws:
        ws.send_text(handshake(ws))
        assert ws.receive_json() == {"type": "paired"}
        yield ws


@contextmanager
def connected(client, name="profile"):
    with paired(client) as ws:
        ws.send_json({"type": "extension_ready", "clientId": name, "flowKeyPresent": True})
        ping(ws)
        yield ws


def test_managed_http_listener_proves_identity_before_receiving_credentials(client, monkeypatch):
    for nonce in ("a0" * 32, "1b" * 32):
        result = client.get("/health", headers={"X-Flow-Challenge": nonce})
        assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        assert result.headers["X-Flow-Proof"] == proof(API_KEY, "flow-takes/api/" + nonce)
        assert API_KEY not in result.text and PAIR_KEY not in result.text
    monkeypatch.delenv("SERVER_API_KEY")
    assert "X-Flow-Proof" not in client.get("/health", headers={"X-Flow-Challenge": nonce}).headers


@pytest.mark.parametrize("challenge", [None, "", "bad", "G" * 64, "0" * 63, "0" * 65])
def test_plain_health_or_invalid_challenge_never_gets_proof(client, challenge):
    headers = {"X-Flow-Challenge": challenge} if challenge is not None else {}
    response = client.get("/health", headers=headers)
    assert response.status_code == 200 and "X-Flow-Proof" not in response.headers


def test_obsolete_http_connector_cannot_register_or_receive_work(client):
    for method, path in (("POST", "/api/ext/hello"), ("POST", "/api/ext/callback"), ("GET", "/api/ext/poll")):
        assert client.request(method, path, headers=ORIGIN).status_code == 403
        assert client.request(method, path, headers={"Authorization": "Bearer " + API_KEY}).status_code == 404
    assert not state.get_bridge().is_extension_connected()


@pytest.mark.parametrize("key", [None, "", "unconfigured", "a" * 63])
def test_invalid_pairing_configuration_stays_disconnected(client, monkeypatch, key):
    if key is None:
        monkeypatch.delenv("FLOW_PAIRING_KEY")
    else:
        monkeypatch.setenv("FLOW_PAIRING_KEY", key)
    with client.websocket_connect(WS, headers=ORIGIN) as ws:
        assert_rejected(ws)
    assert not state.get_bridge().is_extension_connected()


@pytest.mark.parametrize("hello", ['{"type":"extension_ready"}', "", "a" * 63, "A" * 64])
def test_unpaired_and_legacy_clients_cannot_send_session_state(client, hello):
    with client.websocket_connect(WS, headers=ORIGIN) as ws:
        ws.send_text(hello)
        assert_rejected(ws)
    assert not state.get_bridge().is_extension_connected()


def test_proof_is_unique_to_the_open_socket_and_both_peers_must_confirm(client):
    with client.websocket_connect(WS, headers=ORIGIN) as first:
        previous = handshake(first)
        assert not state.get_bridge().is_extension_connected()
    with client.websocket_connect(WS, headers=ORIGIN) as second:
        assert handshake(second) != previous
        second.send_text(previous)
        assert_rejected(second)
    assert not state.get_bridge().is_extension_connected()


@pytest.mark.parametrize(
    "registration",
    [
        {},
        [],
        {"type": "session_ready"},
        {"type": "extension_ready", "clientId": ""},
        {"type": "extension_ready", "clientId": "bad/name"},
        {"type": "extension_ready", "clientId": "x" * 97},
    ],
)
def test_paired_socket_still_requires_a_valid_registration(client, registration):
    with paired(client) as ws:
        ws.send_json(registration)
        assert_rejected(ws)
    assert not state.get_bridge().is_extension_connected()


def test_disconnect_removes_readiness_and_reconnect_checks_current_session(client):
    bridge = state.get_bridge()
    with connected(client) as ws:
        health = client.get("/health").json()
        assert health["status"] == "healthy" and health["transport"] == "ws"
        ws.send_json({"type": "session_unavailable"})
        ping(ws)
        assert not bridge.has_flow_key()
        ws.send_json({"type": "session_ready"})
        ping(ws)
        assert bridge.has_flow_key()
    assert bridge.connected_client_ids() == []
    assert not bridge.has_flow_key() and bridge.active_transport() == "none"

    with paired(client) as ws:
        ws.send_json({"type": "extension_ready", "clientId": "profile", "flowKeyPresent": False})
        refresh = ws.receive_json()
        assert refresh["method"] == "force_refresh" and refresh["force"]
        assert not bridge.has_flow_key()
        acknowledge(ws, {"id": refresh["id"], "ok": True})
        ping(ws)
        assert bridge.has_flow_key()
    assert not client.get("/health").json()["extension_connected"]


def test_duplicate_registration_cannot_steal_an_active_profile(client):
    with connected(client) as first, paired(client) as duplicate:
        duplicate.send_json({"type": "extension_ready", "clientId": "profile", "flowKeyPresent": True})
        assert_rejected(duplicate)
        assert state.get_bridge().connected_client_ids() == ["profile"]
        ping(first)


def test_only_the_selected_profile_can_return_a_pending_result(client):
    bridge = state.get_bridge()
    orphan = AsyncMock()
    bridge.set_orphan_handler(orphan)
    with connected(client, "first") as first, connected(client, "second") as second:
        assert bridge._select_client() is None
        result = client.portal.start_task_soon(
            bridge.api_request, "/v1/credits", None, None, "GET", 3, None, "first"
        )
        request = first.receive_json()
        assert request["method"] == "api_request"
        assert request["params"]["method"] == "GET"
        reply = {"id": request["id"], "status": 200, "data": {"credits": 8}}
        acknowledge(second, {**reply, "data": {"credits": 999}})
        assert not result.done()
        acknowledge(first, reply)
        assert result.result(timeout=2)["data"] == {"credits": 8}
        acknowledge(first, reply)
        ping(first)
        assert not bridge._pending and not bridge._request_clients and not bridge._req_meta
        orphan.assert_not_awaited()


def test_only_the_reply_is_retried_after_timeout_and_reconnect(client):
    bridge = state.get_bridge()
    orphan = AsyncMock()
    bridge.set_orphan_handler(orphan)
    with connected(client) as ws:
        result = client.portal.start_task_soon(
            bridge.api_request, "/example", {"prompt": "test"}, None, "POST", 0.03
        )
        request = ws.receive_json()
        assert request["method"] == "api_request" and request["params"]["method"] == "POST"
        assert result.result(timeout=2)["error"] == "TIMEOUT"
        assert not bridge._pending
        ping(ws)
    reply = {"id": request["id"], "status": 200, "data": {"media_id": "example"}}
    with connected(client, "other") as other:
        acknowledge(other, reply)
        orphan.assert_not_awaited()
    with connected(client) as ws:
        acknowledge(ws, reply)
        acknowledge(ws, reply)
        acknowledge(ws, {"id": "unknown", "status": 200})
        ping(ws)
        orphan.assert_awaited_once()
        data, meta = orphan.await_args.args
        assert data == reply and meta["client_id"] == "profile"
        assert not bridge._pending and not bridge._request_clients and not bridge._req_meta
