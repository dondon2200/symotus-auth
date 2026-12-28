"""stream_image：圖片邊收邊送；狀態碼照轉、連不上回 502、用完一定關掉上游連線。"""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from services import image_proxy


@pytest.fixture()
def upstream(monkeypatch):
    state = {"closed": 0, "seen": None}
    real = httpx.AsyncClient

    def use(handler):
        class C(real):
            def __init__(self, **k):
                super().__init__(transport=httpx.MockTransport(handler), **k)

            async def aclose(self):
                state["closed"] += 1
                await super().aclose()
        monkeypatch.setattr(image_proxy.httpx, "AsyncClient", C)
    return use, state


async def _read(resp, chunks=None):
    out = b""
    async for c in resp.body_iterator:
        out += c
        if chunks is not None:
            chunks -= 1
            if chunks == 0:
                await resp.body_iterator.aclose()      # 瀏覽器中途斷線
                break
    return out


def test_streams_body_and_headers(upstream):
    use, state = upstream

    def handler(req):
        state["seen"] = req
        return httpx.Response(200, stream=httpx.ByteStream(b"x" * 5000),
                              headers={"content-type": "image/png", "content-length": "5000"})
    use(handler)

    async def go():
        r = await image_proxy.stream_image("http://cb/img", headers={"Authorization": "Bearer t"}, params={"path": "/a b"})
        return r, await _read(r)
    r, body = asyncio.run(go())
    assert body == b"x" * 5000 and r.media_type == "image/png" and r.headers["content-length"] == "5000"
    assert state["seen"].url.params["path"] == "/a b" and state["seen"].headers["accept-encoding"] == "identity"
    assert state["closed"] >= 1


def test_upstream_status_passed_through(upstream):
    use, _ = upstream
    use(lambda req: httpx.Response(404, stream=httpx.ByteStream(b"no")))

    async def go():
        r = await image_proxy.stream_image("http://cb/img", headers={}, params={})
        await _read(r)
        return r.status_code
    assert asyncio.run(go()) == 404


def test_connect_error_is_502_and_closes_client(upstream):
    use, state = upstream

    def boom(req):
        raise httpx.ConnectError("x")
    use(boom)
    with pytest.raises(HTTPException) as e:
        asyncio.run(image_proxy.stream_image("http://cb/img", headers={}, params={}))
    assert e.value.status_code == 502 and state["closed"] == 1


def test_client_disconnect_closes_upstream(upstream):
    use, state = upstream

    async def chunks():
        for _ in range(100):
            yield b"y" * 1000
    use(lambda req: httpx.Response(200, content=chunks()))

    async def go():
        r = await image_proxy.stream_image("http://cb/img", headers={}, params={})
        await _read(r, chunks=1)
    asyncio.run(go())
    assert state["closed"] >= 1
