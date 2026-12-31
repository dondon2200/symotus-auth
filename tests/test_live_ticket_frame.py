"""即時單張畫面改用通行證（go2rtc 網址要帶 Camera Backend 核發的 query）。"""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from routers import public_camera as pc


class _Resp:
    def __init__(self, status=200, content=b"", data=None):
        self.status_code, self.content, self._data = status, content, data or {}

    def json(self):
        return self._data


def _client(resp, seen):
    class Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, **kw):
            seen.append((url, kw))
            if isinstance(resp, Exception):
                raise resp
            return resp
    return Client


def test_frame_url_uses_ticket_query_verbatim(monkeypatch):
    seen = []
    monkeypatch.setattr(pc.httpx, "AsyncClient", _client(_Resp(content=b"x" * 5000), seen))
    q = "src=cam2&exp=123&sig=ab%2Bc"
    assert asyncio.run(pc.fetch_live_frame(q)) == b"x" * 5000
    assert seen[0][0] == f"{pc.GO2RTC_BASE}/api/frame.jpeg?{q}"   # 不拆開、不重新編碼
    assert "params" not in seen[0][1]


@pytest.mark.parametrize("resp", [
    _Resp(content=b""),                 # 相機關機：200 空 body
    _Resp(content=b"x" * 100),          # 極小 body 不是有效畫面
    _Resp(status=403, content=b"x" * 5000),   # 通行證無效或過期
    httpx.ConnectError("boom"),
])
def test_frame_none_when_no_picture(monkeypatch, resp):
    monkeypatch.setattr(pc.httpx, "AsyncClient", _client(resp, []))
    assert asyncio.run(pc.fetch_live_frame("src=cam1&exp=1&sig=x")) is None


def test_platform_ticket_calls_backend(monkeypatch):
    seen = []

    async def tok():
        return "T"

    monkeypatch.setattr(pc, "_get_admin_camera_token", tok)
    monkeypatch.setattr(pc.httpx, "AsyncClient", _client(_Resp(data={"query": "src=cam7&exp=9&sig=s", "expires_in": 600}), seen))
    assert asyncio.run(pc._platform_live_ticket(77)) == "src=cam7&exp=9&sig=s"
    assert seen[0][0].endswith("/api/cameras/77/live-ticket")
    assert seen[0][1]["headers"] == {"Authorization": "Bearer T"}


@pytest.mark.parametrize("status", [403, 404, 422])
def test_platform_ticket_none_on_backend_error(monkeypatch, status):
    async def tok():
        return "T"

    monkeypatch.setattr(pc, "_get_admin_camera_token", tok)
    monkeypatch.setattr(pc.httpx, "AsyncClient", _client(_Resp(status=status), []))
    assert asyncio.run(pc._platform_live_ticket(77)) is None


def _call_live_frame(monkeypatch, ticket, frame):
    import time

    async def fake_ticket(camera_id):
        return ticket

    async def fake_frame(q):
        return frame

    async def no_lock(fn, *a):
        return set()

    monkeypatch.setattr(pc, "_platform_live_ticket", fake_ticket)
    monkeypatch.setattr(pc, "fetch_live_frame", fake_frame)
    monkeypatch.setattr(pc, "run_in_threadpool", no_lock)
    exp = int(time.time()) + 60
    return asyncio.run(pc.live_camera_frame(5, exp=exp, sig=pc._live_frame_sig(5, exp), db=None))


def test_live_frame_endpoint(monkeypatch):
    resp = _call_live_frame(monkeypatch, "src=cam5&exp=1&sig=x", b"j" * 4000)
    assert resp.body == b"j" * 4000 and resp.media_type == "image/jpeg"


def test_live_frame_endpoint_errors(monkeypatch):
    with pytest.raises(HTTPException) as e:
        _call_live_frame(monkeypatch, None, None)
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        _call_live_frame(monkeypatch, "src=cam5&exp=1&sig=x", None)
    assert e.value.status_code == 503
