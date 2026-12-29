"""The public runtime exposes one authenticated loopback API and a local extension."""

import asyncio
import socket
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flow_engine.bridge import ExtensionBridge
from flow_server import state
from flow_server.app import app
from flow_server.routes import media

ORIGIN = "chrome-extension://" + "a" * 32
EXT = {"Origin": ORIGIN}
AUTH = {"Authorization": "Bearer local-test"}
WS = "ws://127.0.0.1:51338/ws"


def loopback_client(host="127.0.0.1", peer="127.0.0.1"):
    return TestClient(app, base_url=f"http://{host}:51338", client=(peer, 51337))


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("SERVER_API_KEY", "local-test")
    monkeypatch.delenv("FLOW_EXTENSION_ID", raising=False)
    monkeypatch.setattr(media, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(media, "load_history", lambda: {"history": [{"media_id": "example"}]})
    with loopback_client() as session:
        yield session


@pytest.mark.asyncio
async def test_bridge_never_opens_a_secondary_port(monkeypatch):
    def reject_bind(*args):
        pytest.fail("Bridge attempted to open its own network listener")

    monkeypatch.setattr(socket.socket, "bind", reject_bind)
    bridge = ExtensionBridge()
    await bridge.start()
    assert bridge._loop is asyncio.get_running_loop()
    await bridge.close()


def test_authentication_required_for_every_api_and_download_route(client):
    protected = {
        path: methods
        for path, methods in app.openapi()["paths"].items()
        if path.startswith(("/v1/", "/download/"))
    }
    assert {"/v1/history", "/v1/upload", "/v1/videos/generations", "/download/{filename}"} <= protected.keys()
    for path, methods in protected.items():
        for method, operation in methods.items():
            assert operation.get("security"), (method, path)
            response = client.request(method, path, json={} if method == "post" else None)
            assert response.status_code == 401, (method, path, response.text)
    assert client.get("/sse").status_code == 404
    assert client.post("/messages").status_code == 404


def test_key_is_required_even_when_unset(client, monkeypatch):
    assert client.get("/v1/history", headers={"Authorization": "Bearer wrong"}).status_code == 401
    response = client.get("/v1/history", headers=AUTH)
    assert response.json()["history"][0]["media_id"] == "example"
    assert response.headers["Cache-Control"] == "no-store"
    monkeypatch.delenv("SERVER_API_KEY")
    assert client.get("/v1/history", headers=AUTH).status_code == 503
    assert client.get("/health").status_code == 200


def test_only_regular_media_can_be_downloaded(client, tmp_path):
    image = tmp_path / "frame.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"sample")
    (tmp_path / "history.json").write_text("{}")
    assert client.get("/download/frame.png").status_code == 401
    assert client.get("/download/history.json", headers=AUTH).status_code == 404
    reply = client.get("/download/frame.png", headers=AUTH)
    assert reply.content == image.read_bytes()
    assert reply.headers["Content-Disposition"].startswith("attachment")
    assert reply.headers["X-Content-Type-Options"] == "nosniff"
    try:
        (tmp_path / "linked.png").symlink_to(image)
    except OSError:
        return  # Some Windows accounts cannot create symlinks.
    assert client.get("/download/linked.png", headers=AUTH).status_code == 404


def test_health_exposes_no_session_identity_or_errors(client):
    state.get_bridge()._auth_errors["private-id"] = "private provider message"
    state.get_bridge()._clients["private-id"] = object()
    reply = client.get("/health")
    assert reply.status_code == 200
    assert reply.json() == {
        "extension_connected": True,
        "has_flow_key": False,
        "status": "unauthorized_or_disconnected",
        "transport": "ws",
    }


def test_browser_pages_cannot_reach_local_services(client):
    for origin in ("https://example.org", "null", "http://localhost:51338", ORIGIN + ".example.org"):
        headers = {"Origin": origin, **AUTH}
        assert client.get("/health", headers=headers).status_code == 403
        assert client.get("/v1/history", headers=headers).status_code == 403
        assert client.post("/api/ext/hello", json={"session_id": "test"}, headers=headers).status_code == 403
        with pytest.raises(WebSocketDisconnect) as failure:
            with client.websocket_connect(WS, headers=headers):
                pytest.fail("Ordinary websites cannot open the extension bridge")
        assert failure.value.code == 1008
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(WS):
        pytest.fail("An extension must present its origin")
    assert client.get("/health", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/v1/history", headers={**EXT, **AUTH}).status_code == 403


def test_host_and_peer_must_both_be_local(client):
    for host in ("attacker.example", "localhost.example", "127.0.0.1:51338@other.example"):
        assert client.get("/health", headers={"Host": host}).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(WS, headers={**EXT, "Host": host}):
                pytest.fail("Untrusted host cannot open the extension bridge")
    with loopback_client(peer="192.0.2.33") as remote:
        assert remote.get("/health").status_code == 403
        assert remote.get("/v1/history", headers=AUTH).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with remote.websocket_connect(WS, headers=EXT):
                pytest.fail("Non-local clients cannot open the extension bridge")


def test_pinned_extension_origin(client, monkeypatch):
    monkeypatch.setenv("FLOW_EXTENSION_ID", "a" * 32)
    other = {"Origin": "chrome-extension://" + "b" * 32}
    assert client.get("/health", headers=other).status_code == 403
    assert client.get("/health", headers=EXT).status_code == 200
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(WS, headers=other):
        pytest.fail("Unexpected extension ID")


def test_credits_remain_available_to_the_authorized_local_client(client, monkeypatch):
    bridge = state.get_bridge()
    bridge._clients["test"] = object()
    bridge._tokens["test"] = "ready"
    call = AsyncMock(return_value={"status": 200, "data": {"credits": 8}})
    monkeypatch.setattr(state.get_bridge(), "api_request", call)
    assert client.get("/v1/credits").status_code == 401
    call.assert_not_awaited()
    credits = client.get("/v1/credits", headers=AUTH).json()
    assert credits["client_count"] == 1 and credits["total_credits"] == 8
    call.assert_awaited_once()


def test_ambiguous_submissions_stop_before_upload_or_generation(client, monkeypatch):
    bridge = state.get_bridge()
    call = AsyncMock(side_effect=AssertionError("No work may start for an ambiguous account"))
    monkeypatch.setattr(bridge, "send_message_to", call)
    assert client.post("/v1/upload", headers=AUTH, json={"image_base64": "x"}).status_code == 503
    bridge._clients["first"] = AsyncMock()
    response = client.post(
        "/v1/images/generations", headers={**AUTH, "X-Client-Id": "different"}, json={"prompt": "test"}
    )
    assert response.status_code == 409
    bridge._clients["second"] = AsyncMock()
    for path in (
        "/v1/images/generations",
        "/v1/videos/generations",
        "/v1/audio/generations",
        "/v1/images/layers",
        "/v1/images/svg",
        "/v1/upload",
        "/v1/chat/completions",
    ):
        response = client.post(path, headers={**AUTH, "X-Client-Id": "first"}, json={})
        assert response.status_code == 409, (path, response.text)
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_pinned_request_does_not_switch_if_profile_changes(monkeypatch):
    from starlette.requests import Request

    bridge = ExtensionBridge()
    await bridge.start()
    monkeypatch.setattr(state, "bridge", bridge)
    bridge._clients["first"] = AsyncMock()
    request = Request({"type": "http", "method": "POST", "headers": []})
    binding = state.bind_submission_account(request)
    await anext(binding)
    try:
        assert bridge._select_client() == "first"
        bridge._clients["second"] = AsyncMock()
        assert not await bridge.send_message_to("first", {"id": "should-not-send"})
        assert not await bridge.send_message_to("second", {"id": "should-not-send"})
        bridge._clients["first"].send_text.assert_not_awaited()
        # Drop the original client entirely. A new sole client cannot receive this job.
        del bridge._clients["first"]
        assert bridge._select_client() is None
        assert not await bridge.send_message_to("second", {"id": "should-not-send"})
        bridge._clients["second"].send_text.assert_not_awaited()
    finally:
        await binding.aclose()
        await bridge.close()
    assert bridge._select_client() == "second"
