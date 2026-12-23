"""A generated write is sent exactly once, even on 5xx or 429 (no double execution); a GET is still retried."""
import httpx
import pytest

from action1_mcp.api_client import Action1Client, Action1Credentials, Action1Error, GeneratedClient


def _client(monkeypatch, status, calls):
    async def send(self, request, **kw):
        calls.append(request)
        if request.url.path.endswith("/oauth2/token"):
            return httpx.Response(200, json={"access_token": "T"}, request=request)
        return httpx.Response(status, json={"e": 1}, request=request)

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr("asyncio.sleep", _fast)
    return GeneratedClient(Action1Client(Action1Credentials("k", "s")))


@pytest.mark.parametrize("status", [429, 500, 503])
@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
async def test_write_not_retried(monkeypatch, status, method):
    calls = []
    gc = _client(monkeypatch, status, calls)
    with pytest.raises(Action1Error):
        await gc.request(method, "/organizations/o1", json_body={"a": 1} if method != "DELETE" else None)
    assert len([c for c in calls if not c.url.path.endswith("/oauth2/token")]) == 1


async def test_get_is_retried(monkeypatch):
    calls = []
    gc = _client(monkeypatch, 503, calls)
    with pytest.raises(Action1Error):
        await gc.request("GET", "/organizations")
    assert len([c for c in calls if not c.url.path.endswith("/oauth2/token")]) == 3
