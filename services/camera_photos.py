"""相機照片清單：一律問 Camera Backend 的 GET /api/cameras/{id}/photos。

換過機的相機，照片分散在歷任機器的序號資料夾；哪張屬於哪台相機由 Camera Backend 依換機紀錄判斷
（與縮時送件同一套規則）。auth 不自己用序號組路徑，也不自己算換機時間。
"""
import asyncio
import re
import time
from datetime import date
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx

from services import camera_backend

PAGE_MAX = 500            # Camera Backend 單頁上限
DAY_TTL = 300.0           # 某台相機某一天的照片清單快取秒數
DAY_MISS_REFRESH = 15.0   # 快取裡找不到、且清單已超過這個秒數才重抓（可能是剛上傳的照片）
_DAY_CACHE_MAX = 64

_NAME_DAY = re.compile(r"/(\d{4})_(\d{2})_(\d{2})_[^/]*$")
_FOLDER_DAY = re.compile(r"/(\d{4}-\d{2}-\d{2})/")

_day_cache: dict[tuple[int, str], tuple[float, dict[str, str]]] = {}
_inflight: dict[tuple[int, str], asyncio.Task] = {}


class PhotosUnavailable(Exception):
    """照片清單暫時讀不到。不可當成「沒有照片」。"""


def clear_cache() -> None:
    _day_cache.clear()
    _inflight.clear()


def day_of(value: Optional[str]) -> Optional[str]:
    """時間字串的日期部分（YYYY-MM-DD）；空的或格式不對回 None。"""
    try:
        return date.fromisoformat((value or "").strip()[:10]).isoformat()
    except ValueError:
        return None


async def get_photos(client: httpx.AsyncClient, cam_token: str, camera_id: int, *,
                     start: Optional[str] = None, end: Optional[str] = None,
                     limit: int = 100, offset: int = 0) -> httpx.Response:
    params: dict = {"limit": max(1, min(limit, PAGE_MAX)), "offset": max(0, offset)}
    if start:
        params["start_date"] = start
    if end:
        params["end_date"] = end
    try:
        return await client.get(f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{int(camera_id)}/photos",
                                headers={"Authorization": f"Bearer {cam_token}"}, params=params)
    except httpx.HTTPError as e:
        raise PhotosUnavailable(str(e)) from e


async def list_day(client: httpx.AsyncClient, cam_token: str, camera_id: int, day: str) -> list[dict]:
    """某一天的全部照片（新到舊）；任何一頁讀不到就丟 PhotosUnavailable，不回殘缺的清單。"""
    out: list[dict] = []
    while True:
        r = await get_photos(client, cam_token, camera_id, start=day, end=day, limit=PAGE_MAX, offset=len(out))
        if r.status_code != 200:
            raise PhotosUnavailable(f"HTTP {r.status_code}")
        data = r.json().get("data") or {}
        files = data.get("files") or []
        out.extend(files)
        if not files or len(out) >= int(data.get("total") or 0):
            return out


def signed_params(image_url: str) -> dict:
    """image_url 裡的期限與簽章；轉發單張照片時要原樣帶著。"""
    q = parse_qs(urlsplit(image_url or "").query)
    return {k: q[k][0] for k in ("exp", "sig") if q.get(k)}


async def _load_day(cam_token: str, camera_id: int, day: str) -> dict[str, str]:
    async with httpx.AsyncClient(timeout=30) as client:
        files = await list_day(client, cam_token, camera_id, day)
    photos = {str(f["path"]): str(f.get("image_url") or "") for f in files if f.get("path")}
    while len(_day_cache) >= _DAY_CACHE_MAX:
        _day_cache.pop(next(iter(_day_cache)))
    _day_cache[(camera_id, day)] = (time.monotonic(), photos)
    return photos


async def _day_photos(cam_token: str, camera_id: int, day: str, path: str) -> dict[str, str]:
    key = (camera_id, day)
    hit = _day_cache.get(key)
    if hit:
        age = time.monotonic() - hit[0]
        if age < DAY_TTL and (path in hit[1] or age < DAY_MISS_REFRESH):
            return hit[1]
    # 相簿一次開很多張：同一天只抓一次，其他請求等同一個結果
    task = _inflight.get(key)
    if task is None:
        _day_cache.pop(key, None)
        task = asyncio.create_task(_load_day(cam_token, camera_id, day))
        _inflight[key] = task
        task.add_done_callback(lambda t: (_inflight.pop(key, None), t.cancelled() or t.exception()))
    return await asyncio.shield(task)


async def find_photo(cam_token: str, camera_id: int, path: str) -> Optional[str]:
    """path 是這台相機的照片就回它的 image_url，不是回 None；清單讀不到丟 PhotosUnavailable。"""
    days = []
    m = _NAME_DAY.search(path)
    if m:
        days.append("-".join(m.groups()))
    m = _FOLDER_DAY.search(path)
    if m and m.group(1) not in days:
        days.append(m.group(1))
    for day in days:
        if day_of(day) is None:
            continue
        photos = await _day_photos(cam_token, int(camera_id), day, path)
        if path in photos:
            return photos[path]
    return None
