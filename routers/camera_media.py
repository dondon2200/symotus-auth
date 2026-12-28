"""相機影像：縮圖、即時畫面網址、NAS 照片列表與下載、照片打包。"""
import asyncio
import os
import time as _time
from datetime import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from models import User
from permissions.actions import feature_to_action
from permissions.engine import visible_camera_ids
from permissions.gate import require_perm
from permissions.scope import (
    nas_path_is_safe, platform_camera_token, resolve_serial, serial_from_path,
)
from services import camera_backend
from services.billing_v2 import assert_camera_unlocked, locked_camera_ids
from services.image_proxy import stream_image

router = APIRouter(prefix="/cameras", tags=["cameras"])


@router.get("/thumbnails/latest")
async def get_thumbnails(
    ids: str = "",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取得相機縮圖（驗證每個 id 的存取權限）"""

    def viewable_ids():
        allowed_ids = camera_backend.get_allowed_camera_ids(current_user, db)
        requested_ids = [int(i) for i in ids.split(",") if i.strip().isdigit()]

        # 過濾掉沒有權限的 id
        if allowed_ids is not None:
            requested_ids = [i for i in requested_ids if i in allowed_ids]
        # 計費 v2：非管理員拿不到鎖定相機的縮圖（只略過該台，不整包失敗）
        if current_user.role != "symotus_admin":
            locked = locked_camera_ids(db)
            requested_ids = [i for i in requested_ids if i not in locked]
        return requested_ids

    requested_ids = await run_in_threadpool(viewable_ids)

    if not requested_ids:
        return {}

    cam_token = await platform_camera_token(db)
    result: dict = {}
    if cam_token:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/thumbnails/latest",
                headers={"Authorization": f"Bearer {cam_token}"},
                params={"ids": ",".join(str(i) for i in requested_ids)},
            )
        if resp.status_code == 200 and resp.content:
            try:
                data = resp.json()
                if isinstance(data, dict):
                    result = data
            except ValueError:
                pass

    return result


@router.get("/{camera_id}/live-frame-url")
def get_live_frame_url(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """回傳簽章過的公開即時截圖 URL（給 AI 助理/LINE 用，30 分鐘有效）
    供「看一下畫面」這類需要真正即時畫面（非 NAS 歷史照片）的請求使用
    """
    import time as _time
    from routers.public_camera import _live_frame_sig

    # 即時截圖等同看即時畫面
    require_perm(db, current_user, "stream", camera_id)

    exp = int(_time.time()) + 1800
    sig = _live_frame_sig(camera_id, exp)
    frontend_url = os.getenv("FRONTEND_URL", "https://admin.symotus.com")
    url = f"{frontend_url}/auth-api/cameras/public/live-frame/{camera_id}?exp={exp}&sig={sig}"
    return {"url": url}


async def resolve_nas_token(db: Session, current_user: User, camera_id, feature: str = "photos.view") -> str:
    """檢查功能權限後回傳 NAS 照片用的 Camera Backend token；照片清單、打包下載共用。
    沒指定相機時 Camera Backend 會回預設目錄，無法對到某一台相機，所以只開放給平台成員。"""
    if camera_id:
        await run_in_threadpool(require_perm, db, current_user, feature_to_action(feature), int(camera_id))
    elif await run_in_threadpool(visible_camera_ids, db, current_user) is not None:
        raise HTTPException(404, "相機不存在")
    return await platform_camera_token(db)


# ── NAS Images proxy ───────────────────────────────────────────────────────────

@router.get("/nas/images")
async def nas_images(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """NAS 照片列表 proxy
    照片按日期存在子資料夾 /homes/firmness/{serial}/YYYY-MM-DD/
    用 asyncio.gather 並行查詢所有日期資料夾，速度快
    """
    # 只轉發這幾個參數：folder_path 之類的路徑參數不可由使用者指定（平台 token 讀得到所有相機的資料夾）
    params = {k: v for k, v in request.query_params.items()
              if k in ("camera_id", "limit", "offset", "start_time", "end_time")}
    camera_id = params.get("camera_id")

    cam_token = await resolve_nas_token(db, current_user, camera_id, "photos.view")

    return await list_nas_images_backend(cam_token, camera_id, params)


async def list_nas_images_backend(cam_token: str, camera_id, params: dict):
    """共用 NAS 照片列表核心：解析 serial → 掃日期資料夾 → 分頁蒐集照片。
    供登入版 /cameras/nas/images 與公開分享 /cameras/public/{token}/images 共用；
    權限與 token 由呼叫端負責，camera_id 必須由呼叫端決定（公開端點強制取自邀請）。"""
    from datetime import timedelta

    limit = int(params.get("limit", 30))
    offset = int(params.get("offset", 0))
    start_time = params.get("start_time")
    end_time = params.get("end_time")

    async with httpx.AsyncClient(timeout=30) as client:
        # 1. 取得 device_serial_id
        serial = None
        if camera_id:
            cam_resp = await client.get(
                f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
                headers={"Authorization": f"Bearer {cam_token}"},
            )
            if cam_resp.status_code == 200:
                cam_data = cam_resp.json()
                basic = cam_data.get("basic_info", cam_data)
                serial = (
                    basic.get("device_serial_id") or
                    basic.get("serial_id") or
                    basic.get("serial")
                )

        if not serial:
            resp = await client.get(
                f"{camera_backend.CAMERA_BACKEND_URL}/api/camera/nas/images",
                headers={"Authorization": f"Bearer {cam_token}"},
                params=params,
            )
            try:
                return JSONResponse(status_code=resp.status_code, content=resp.json())
            except Exception:
                return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})

        base_path = f"/homes/firmness/{serial}"

        # 2. 產生日期列表（最新在前）
        now = datetime.utcnow()
        if end_time:
            try:
                end_dt = datetime.fromisoformat(end_time.replace("T", " ").split(".")[0]).date()
            except Exception:
                end_dt = now.date()
        else:
            end_dt = now.date()

        if start_time:
            try:
                start_dt = datetime.fromisoformat(start_time.replace("T", " ").split(".")[0]).date()
            except Exception:
                start_dt = end_dt - timedelta(days=30)
        else:
            start_dt = end_dt - timedelta(days=365)  # 預設查一年

        date_list = []
        cur = end_dt
        while cur >= start_dt and len(date_list) < 400:
            date_list.append(cur.strftime("%Y-%m-%d"))
            cur -= timedelta(days=1)

        # 3. 並行查所有日期資料夾的 total
        async def get_folder_total(date_str: str):
            try:
                r = await client.get(
                    f"{camera_backend.CAMERA_BACKEND_URL}/api/camera/nas/images",
                    headers={"Authorization": f"Bearer {cam_token}"},
                    params={
                        "camera_id": camera_id,
                        "folder_path": f"{base_path}/{date_str}",
                        "limit": 1,
                        "offset": 0,
                    },
                )
                if r.status_code == 200:
                    total = r.json().get("data", {}).get("total", 0)
                    return (date_str, total)
            except Exception:
                pass
            return (date_str, 0)

        sem = asyncio.Semaphore(10)  # 最多同時 10 個請求，避免 OOM
        async def get_folder_total_safe(date_str: str):
            async with sem:
                return await get_folder_total(date_str)
        results = await asyncio.gather(*[get_folder_total_safe(d) for d in date_list])
        folder_totals = {d: t for d, t in results if t > 0}
        active_dates = [d for d in date_list if folder_totals.get(d, 0) > 0]
        total_count = sum(folder_totals.values())

        # 4. 根據 offset/limit 取照片
        # Camera Backend 每次最多回傳 30 筆，超過會回 0，需分批取
        CAM_MAX = 30
        collected = []
        skipped = 0
        for date_str in active_dates:
            folder_total = folder_totals[date_str]
            if skipped + folder_total <= offset:
                skipped += folder_total
                continue
            folder_offset = offset - skipped if skipped < offset else 0
            need = limit - len(collected)
            # 分批取，每批最多 CAM_MAX 筆
            while need > 0:
                chunk = min(need, CAM_MAX)
                r = await client.get(
                    f"{camera_backend.CAMERA_BACKEND_URL}/api/camera/nas/images",
                    headers={"Authorization": f"Bearer {cam_token}"},
                    params={
                        "camera_id": camera_id,
                        "folder_path": f"{base_path}/{date_str}",
                        "limit": chunk,
                        "offset": folder_offset,
                    },
                )
                if r.status_code != 200:
                    break
                files = r.json().get("data", {}).get("files", [])
                if not files:
                    break
                for f in files:
                    f["date"] = date_str
                    # 從 image_url 解析時間（檔名格式通常為 HHMMSS.jpg）
                    if "image_url" in f and not f.get("taken_at"):
                        try:
                            import re as _re
                            img = f["image_url"]
                            # 嘗試從路徑或 query string 中取出 6 位數字
                            m = _re.search(r"[/=](\d{6})\.jpe?g", img, _re.IGNORECASE)
                            if not m:
                                m = _re.search(r"(\d{6})\.jpe?g", img, _re.IGNORECASE)
                            if m:
                                t = m.group(1)
                                hh, mm, ss = int(t[0:2]), int(t[2:4]), int(t[4:6])
                                if hh < 24 and mm < 60 and ss < 60:
                                    f["taken_at"] = f"{date_str}T{t[0:2]}:{t[2:4]}:{t[4:6]}"
                        except Exception:
                            pass
                collected.extend(files)
                folder_offset += len(files)
                need -= len(files)
                if len(files) < chunk:
                    break  # 該日資料夾已取完
            skipped += folder_total
            if len(collected) >= limit:
                break

        return JSONResponse(status_code=200, content={
            "success": True,
            "data": {
                "files": collected[:limit],
                "total": total_count,
                "returned": len(collected[:limit]),
                "offset": offset,
                "limit": limit,
            },
            "debug": {
                "folder_path": base_path,
                "date_folders_found": active_dates,
            }
        })


def _nas_image_request(request: Request) -> tuple:
    """取出並驗證 /nas/image 的 path，回 (serial, is_thumb, 轉發參數)。

    path 不安全（../、反斜線、多重編碼）一律 404；serial 在非 /homes/firmness/{serial}/ 版型時為 None，
    由呼叫端決定能否放行（只有 admin 可讀非序號版型，例如沒有序號的相機）。
    轉發參數只帶驗證過的 path 與 thumbnail：Camera Backend 只讀 path，
    原樣轉發 query string 會讓「閘門看的 path」與「後端讀的 path」不一致（例如重複的 path 參數）。"""
    qp = request.query_params
    path = qp.get("path") or qp.get("file_path") or ""
    if not nas_path_is_safe(path):
        raise HTTPException(404, "相機不存在")
    serial = serial_from_path(path)
    thumb = qp.get("thumbnail")
    is_thumb = str(thumb or "").lower() in ("1", "true", "yes")
    params = {"path": path}
    if thumb is not None:
        params["thumbnail"] = thumb
    return serial, is_thumb, params


@router.get("/nas/image")
async def nas_image(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """NAS 單張照片：由路徑的序號找到相機，縮圖要 view、原圖要 download，通過才轉發。"""
    serial, is_thumb, params = _nas_image_request(request)
    if serial is None:
        # 非序號版型（沒有序號的相機，如正式站 83 號）：Camera Backend 對這類相機忽略 camera_id、
        # 一律回同一個預設目錄，路徑無法可靠對到某一台相機，只放行可見範圍不受限的平台成員。
        if await run_in_threadpool(visible_camera_ids, db, current_user) is not None:
            raise HTTPException(404, "相機不存在")
    else:
        cam_id = await resolve_serial(db, serial)
        if cam_id is None:
            raise HTTPException(404, "相機不存在")
        await run_in_threadpool(require_perm, db, current_user, "view" if is_thumb else "download", cam_id)
    cam_token = await platform_camera_token(db)
    await run_in_threadpool(db.close)   # 傳圖期間不佔用資料庫連線
    return await stream_image(f"{camera_backend.CAMERA_BACKEND_URL}/api/camera/nas/image",
                              headers={"Authorization": f"Bearer {cam_token}"}, params=params)


# ── 照片打包下載（R-015）──────────────────────────────────────────
# 兩段式：登入的人先 POST 取得一條 5 分鐘內有效的簽章網址，瀏覽器再用一般連結下載。
# 不直接用帶 Authorization 的 fetch：那樣整包（可能數 GB）會先進瀏覽器記憶體。
PHOTO_ARCHIVE_URL_TTL = 300


async def camera_serial_for_archive(cam_token: str, camera_id: int) -> str:
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    if r.status_code != 200:
        return ""
    data = r.json()
    basic = data.get("basic_info", data)
    return str(basic.get("device_serial_id") or basic.get("serial_id") or basic.get("serial") or "")


@router.post("/{camera_id:int}/photo-archive")
async def create_photo_archive_link(
    camera_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """回傳這台相機某段日期的照片壓縮檔下載網址（簽章、5 分鐘內要開始下載）。
    body：{"start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD"}，最多 31 天。"""
    from routers.public_camera import photo_archive_busy, photo_archive_sig
    from services.photo_archive import ArchiveRangeError, parse_range

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        days = parse_range(str(body.get("start_date") or ""), str(body.get("end_date") or ""))
    except ArchiveRangeError as e:
        raise HTTPException(400, detail={"code": e.code, "message": e.message})

    def check():
        allowed_ids = camera_backend.get_allowed_camera_ids(current_user, db)
        if allowed_ids is not None and camera_id not in allowed_ids:
            raise HTTPException(403, detail={"code": "CAMERA_FORBIDDEN", "message": "無此相機的存取權限"})
        assert_camera_unlocked(db, current_user, camera_id)

    await run_in_threadpool(check)

    cam_token = await resolve_nas_token(db, current_user, camera_id, "photos.download")
    if not await camera_serial_for_archive(cam_token, camera_id):
        raise HTTPException(404, detail={"code": "ARCHIVE_NO_SERIAL", "message": "找不到這台相機的照片資料夾"})
    # 下載是瀏覽器直接開網址，那一步的 429 前端接不到；在這裡先擋，畫面才有提示
    if photo_archive_busy():
        raise HTTPException(429, detail={"code": "ARCHIVE_BUSY", "message": "目前有其他人在打包下載，請稍後再試"})

    start, end = days[0], days[-1]
    exp = int(_time.time()) + PHOTO_ARCHIVE_URL_TTL
    sig = photo_archive_sig(camera_id, current_user.id, start, end, exp)
    return {
        "url": f"/cameras/public/photo-archive/zip?camera_id={camera_id}&start={start}&end={end}"
               f"&uid={current_user.id}&exp={exp}&sig={sig}",
        "expires_in": PHOTO_ARCHIVE_URL_TTL,
        "days": len(days),
    }
