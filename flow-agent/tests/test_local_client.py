import urllib.request

import pytest

from flow_server.local_client import open_url


@pytest.mark.parametrize("target", [
    "http://127.0.0.1:8001/v1/history",
    "http://localhost:8001/download/shot.mp4",
])
def test_local_client_key_is_not_redirectable(monkeypatch, target):
    monkeypatch.setenv("SERVER_API_KEY", "local-credential")
    monkeypatch.setenv("OPENAI_API_PORT", "8001")
    calls = []
    monkeypatch.setattr(urllib.request.OpenerDirector, "open",
                        lambda self, req, timeout: calls.append(req))
    open_url(target, timeout=1)
    assert calls[0].unredirected_hdrs == {"Authorization": "Bearer local-credential"}


@pytest.mark.parametrize("target", [
    "https://media.example/file.mp4", "http://127.0.0.1:9999/v1/status",
    "http://localhost:8001@example.org/v1/credits", "http://localhost:8001/health",
])
def test_local_client_never_shares_key_with_other_services(monkeypatch, target):
    monkeypatch.setenv("SERVER_API_KEY", "local-credential")
    monkeypatch.setenv("OPENAI_API_PORT", "8001")
    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: calls.append(req))
    open_url(urllib.request.Request(target), timeout=1)
    assert calls[0].get_header("Authorization") is None
