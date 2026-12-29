from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from flow_engine.bridge import ExtensionBridge
from flow_server.models import VideoGenerationRequest
from flow_server.routes import generation, system


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [{"status": 503, "error": "NO_FLOW_KEY"}, {"status": 200, "data": {}}, {"status": 401, "data": {}}],
)
async def test_missing_balance_is_not_payment_error(monkeypatch, response):
    b = AsyncMock()
    b.api_request.return_value = response
    monkeypatch.setattr(generation, "get_active_bridge", AsyncMock(return_value=b))
    with pytest.raises(HTTPException) as err:
        await generation._generate_video(VideoGenerationRequest(prompt="test", duration=8), "client")
    assert err.value.status_code == 503


@pytest.mark.asyncio
async def test_real_zero_is_payment_error(monkeypatch):
    b = AsyncMock()
    b.api_request.return_value = {"status": 200, "data": {"credits": 0}}
    monkeypatch.setattr(generation, "get_active_bridge", AsyncMock(return_value=b))
    with pytest.raises(HTTPException) as err:
        await generation._generate_video(VideoGenerationRequest(prompt="test", duration=8), "client")
    assert err.value.status_code == 402


@pytest.mark.asyncio
async def test_unknown_pool_not_zero(monkeypatch):
    b = ExtensionBridge()
    b._clients["profile"] = object()
    b.api_request = AsyncMock(return_value={"status": 503, "error": "NO_FLOW_KEY"})
    monkeypatch.setattr(system, "get_active_bridge", AsyncMock(return_value=b))
    result = await system.get_flow_credits(None)
    assert result["total_credits"] is None
    assert result["clients"][0]["error"] == "NO_FLOW_KEY"


def test_credit_balance_never_selects_another_account():
    bridge = ExtensionBridge()
    bridge._clients["empty"] = object()
    assert bridge._select_client() == bridge._select_client_for_cost(12) == "empty"
    bridge._clients["funded"] = object()
    bridge._credits = {"funded": 778, "empty": 0}
    assert bridge._select_client() is None
    assert bridge._select_client_for_cost(12) is None
    assert bridge._is_unauthenticated({"status": 503, "error": "NO_FLOW_KEY"})


@pytest.mark.asyncio
async def test_auth_failure_does_not_switch_to_another_account(monkeypatch):
    bridge = ExtensionBridge()
    bridge._clients["second"] = object()
    run = AsyncMock(return_value={"status": 401})
    refresh = AsyncMock(return_value=False)
    monkeypatch.setattr(bridge, "_select_client", lambda: "first")
    monkeypatch.setattr(bridge, "_run_api_request", run)
    monkeypatch.setattr(bridge, "_force_refresh_client", refresh)

    result = await bridge.api_request("/v1/credits", None, None, "GET")
    assert result["auth_error"] is True
    refresh.assert_awaited_once_with("first")
    run.assert_awaited_once()
    assert run.await_args.args[0] == "first"


@pytest.mark.asyncio
async def test_explicit_credit_query_does_not_borrow_other_account(monkeypatch):
    bridge = ExtensionBridge()
    bridge._clients["funded"] = object()
    run = AsyncMock(return_value={"status": 503, "error": "NO_FLOW_KEY"})
    monkeypatch.setattr(bridge, "_run_api_request", run)
    monkeypatch.setattr(bridge, "_force_refresh_client", AsyncMock())
    result = await bridge.api_request("/v1/credits", None, None, "GET", client_id="broken")
    assert result["error"] == "NO_FLOW_KEY"
    assert run.await_count == 2
    assert all(call.args[0] == "broken" for call in run.await_args_list)


@pytest.mark.asyncio
async def test_media_url_uses_requested_account(monkeypatch):
    from flow_server.routes import media

    bridge = AsyncMock()
    bridge.request_media_url.return_value = "https://flow-content.google/video/test"
    monkeypatch.setattr(media, "get_active_bridge", AsyncMock(return_value=bridge))
    await media.resolve_media_url("video-id", "second-account")
    bridge.request_media_url.assert_awaited_once_with("video-id", client_id="second-account")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, expected",
    [
        ({"status": 401}, "GOOGLE_SIGN_IN_REQUIRED"),
        ({"status": 403, "error": "CAPTCHA_FAILED: timeout"}, "FLOW_CHALLENGE_REQUIRED"),
        ({"status": 400, "data": {"error": {"message": "UNUSUAL_ACTIVITY"}}}, "FLOW_CHALLENGE_REQUIRED"),
    ],
)
async def test_failed_generation_is_not_replayed(monkeypatch, failure, expected):
    bridge = ExtensionBridge()
    run = AsyncMock(return_value=failure)
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(bridge, "_run_api_request", run)
    monkeypatch.setattr(bridge, "_force_refresh_client", refresh)

    result = await bridge.api_request("/generate", {}, client_id="chosen")
    assert result["error"] == expected
    refresh.assert_not_awaited()
    run.assert_awaited_once()
    assert run.await_args.args[0] == "chosen"


@pytest.mark.asyncio
async def test_refresh_waits_for_explicit_outcome_and_cleans_pending(monkeypatch):
    b = ExtensionBridge()
    await b.start()
    b._clients["client"] = object()

    async def send(cid, msg):
        b._route_response(msg["id"], {"id": msg["id"], "ok": False, "error": "GOOGLE_SIGN_IN_REQUIRED"})
        return True

    monkeypatch.setattr(b, "send_message_to", send)
    assert await b._force_refresh_client("client") is False
    assert b._auth_errors["client"] == "GOOGLE_SIGN_IN_REQUIRED"
    assert not b._pending
    assert not b._auth_recovery_tasks
