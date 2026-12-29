"""Readiness and recovery of paired profiles, with no browser or provider access."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from flow_engine.bridge import ExtensionBridge
from flow_server import state
from flow_server.routes import system


@pytest.fixture
async def bridge(monkeypatch):
    active = ExtensionBridge()
    await active.start()
    monkeypatch.setattr(state, "bridge", active)
    active._clients["profile"] = object()
    try:
        yield active
    finally:
        await active.close()


@pytest.mark.asyncio
async def test_simultaneous_refreshes_share_one_session_check(bridge, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def refresh(cid):
        calls.append(cid)
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(bridge, "_refresh_client_auth", refresh)
    registration = asyncio.create_task(bridge._request_flow_tab_for("profile"))
    await asyncio.wait_for(started.wait(), timeout=2)
    manual = asyncio.create_task(bridge._force_refresh_client("profile"))
    await asyncio.sleep(0)
    release.set()
    await registration
    assert await manual is True
    assert calls == ["profile"]
    assert not bridge._auth_recovery_tasks


@pytest.mark.asyncio
async def test_refresh_clears_stale_readiness_until_correlated_success(bridge, monkeypatch):
    bridge._tokens["profile"] = "stale"

    async def send(cid, msg):
        assert cid == "profile"
        assert not bridge.has_flow_key()
        assert msg["method"] == "force_refresh" and msg["force"]
        bridge._route_response(msg["id"], {"id": msg["id"], "ok": True})
        return True

    monkeypatch.setattr(bridge, "send_message_to", send)
    assert await bridge._force_refresh_client("profile")
    assert await bridge.health_check()
    assert not bridge._pending


@pytest.mark.asyncio
async def test_wait_for_extension_requires_connected_and_ready_profile(bridge):
    bridge._tokens["stale"] = "ready"
    assert not await bridge.health_check()
    bridge._tokens["profile"] = "ready"
    assert await bridge.wait_for_extension(timeout=1)
    del bridge._clients["profile"]
    assert not await bridge.health_check()


@pytest.mark.asyncio
@pytest.mark.parametrize("ready_profile", [False, True])
async def test_refresh_endpoint_only_probes_profiles_missing_a_session(bridge, monkeypatch, ready_profile):
    if ready_profile:
        bridge._clients["signed-in"] = object()
        bridge._tokens["signed-in"] = "ready"
    sent = []

    async def send(cid, msg):
        sent.append((cid, msg))
        bridge._route_response(msg["id"], {"ok": True})
        return True

    monkeypatch.setattr(bridge, "send_message_to", send)
    result = await system.refresh_tokens(x_client_id=None)
    assert result["nudged"] == 1
    assert len(sent) == 1
    cid, msg = sent[0]
    assert cid == "profile"
    assert msg["method"] == "force_refresh" and msg["force"] and msg["id"]
    assert result["clients"][0]["ok"] is True
    assert bridge.active_transport() == "ws"
    assert bridge.client_has_flow_key("profile")
    assert (await system.refresh_tokens(x_client_id=None))["nudged"] == 0


@pytest.mark.asyncio
async def test_explicit_refresh_reports_failed_delivery(bridge, monkeypatch):
    bridge._tokens["profile"] = "ready"
    monkeypatch.setattr(bridge, "send_message_to", AsyncMock(return_value=False))
    result = await system.refresh_tokens(x_client_id="profile")
    assert result["clients"][0]["ok"] is False
    assert result["clients"][0]["error"] == "EXTENSION_DISCONNECTED"
    assert not bridge.has_flow_key()
    assert not bridge._pending
    assert not bridge._auth_recovery_tasks
