"""把上游的圖片邊收邊送給瀏覽器，不先整張讀進記憶體（原圖一張可達數 MB，相簿一次開很多張）。"""
import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask


async def stream_image(url: str, *, headers: dict, params: dict) -> StreamingResponse:
    """上游狀態碼照轉；連不上回 502。瀏覽器中途斷線時會關掉上游連線。"""
    client = httpx.AsyncClient(timeout=30)
    try:
        # identity：要求上游不壓縮，Content-Length 才會等於實際送出的位元組數
        req = client.build_request("GET", url, params=params, headers={**headers, "Accept-Encoding": "identity"})
        resp = await client.send(req, stream=True)
    except httpx.HTTPError:
        await client.aclose()
        raise HTTPException(502, "暫時無法取得圖片，請稍後再試")
    except BaseException:
        await client.aclose()
        raise

    async def close() -> None:
        await resp.aclose()
        await client.aclose()

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await close()

    out = {k: resp.headers[k] for k in ("content-length", "content-encoding") if k in resp.headers}
    return StreamingResponse(body(), status_code=resp.status_code, headers=out,
                             media_type=resp.headers.get("content-type", "image/jpeg"),
                             background=BackgroundTask(close))
