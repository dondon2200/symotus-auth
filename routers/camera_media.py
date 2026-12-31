"""相機影像：縮圖、即時畫面網址、NAS 照片列表與下載、照片打包。"""
import os
import time as _time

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
    nas_path_is_safe, platform_camera_token, resolve_serial_cameras, serial_from_path,
)
from services import camera_backend, camera_photos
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
    """相機照片列表 proxy：換過機的相機含歷任機器的照片。"""
    # 只轉發這幾個參數：folder_path 之類的路徑參數不可由使用者指定（平台 token 讀得到所有相機的資料夾）
    params = {k: v for k, v in request.query_params.items()
              if k in ("camera_id", "limit", "offset", "start_time", "end_time")}
    camera_id = params.get("camera_id")

    cam_token = await resolve_nas_token(db, current_user, camera_id, "photos.view")

    return await list_nas_images_backend(cam_token, camera_id, params)


async def list_nas_images_backend(cam_token: str, camera_id, params: dict):
    """共用照片列表核心，供登入版 /cameras/nas/images 與公開分享 /cameras/public/{token}/images 共用；
    權限與 token 由呼叫端負責，camera_id 必須由呼叫端決定（公開端點強制取自邀請）。

    照片由 Camera Backend 依換機紀錄合併歷任機器（services/camera_photos.py）。
    start_time／end_time 只取日期部分；讀不到照片時回錯誤狀態碼，不回 0 張。"""
    limit = int(params.get("limit", 30))
    offset = int(params.get("offset", 0))

    async with httpx.AsyncClient(timeout=30) as client:
        if not camera_id:
            # 沒指定相機（只開放給平台成員）：照舊回 Camera Backend 的預設目錄
            resp = await client.get(
                f"{camera_backend.CAMERA_BACKEND_URL}/api/camera/nas/images",
                headers={"Authorization": f"Bearer {cam_token}"},
                params=params,
            )
            try:
                return JSONResponse(status_code=resp.status_code, content=resp.json())
            except Exception:
                return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})

        start = camera_photos.day_of(params.get("start_time"))
        end = camera_photos.day_of(params.get("end_time"))
        if start and end and start > end:
            data: dict = {}
        else:
            try:
                resp = await camera_photos.get_photos(client, cam_token, int(camera_id),
                                                      start=start, end=end, limit=limit, offset=offset)
            except camera_photos.PhotosUnavailable:
                raise HTTPException(503, "暫時讀不到照片，請稍後再試")
            if resp.status_code != 200:
                try:
                    return JSONResponse(status_code=resp.status_code, content=resp.json())
                except ValueError:
                    return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})
            data = resp.json().get("data") or {}

    files = data.get("files") or []
    for f in files:
        f["date"] = str(f.get("taken_at") or "")[:10]
    return JSONResponse(status_code=200, content={
        "success": True,
        "data": {
            "files": files,
            "total": data.get("total") or 0,
            "returned": len(files),
            "offset": offset,
            "limit": limit,
        },
        # 有照片的日期（新到舊），不受分頁影響；欄位名沿用舊版，前端照這個取
        "debug": {"date_folders_found": [d["date"] for d in data.get("days") or []]},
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


async def _photo_owner(cam_token: str, cam_ids: list, path: str) -> tuple:
    """在候選相機裡找出這張照片屬於哪一台，回 (camera_id, 簽章參數)；都不是回 404。"""
    for cid in cam_ids:
        try:
            url = await camera_photos.find_photo(cam_token, cid, path)
        except camera_photos.PhotosUnavailable:
            raise HTTPException(503, "暫時無法驗證圖片路徑，請稍後再試")
        if url is not None:
            return cid, camera_photos.signed_params(url)
    raise HTTPException(404, "相機不存在")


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
        cam_ids = await resolve_serial_cameras(db, serial)
        if not cam_ids:
            raise HTTPException(404, "相機不存在")
        cam_id = cam_ids[0]
        if len(cam_ids) > 1 and await run_in_threadpool(visible_camera_ids, db, current_user) is not None:
            # 這台機器在多台相機用過：照片屬於哪一台，要看拍攝當下它裝在哪裡
            cam_id, signed = await _photo_owner(await platform_camera_token(db), cam_ids, params["path"])
            params.update(signed)
        await run_in_threadpool(require_perm, db, current_user, "view" if is_thumb else "download", cam_id)
    cam_token = await platform_camera_token(db)
    await run_in_threadpool(db.close)   # 傳圖期間不佔用資料庫連線
    return await stream_image(f"{camera_backend.CAMERA_BACKEND_URL}/api/camera/nas/image",
                              headers={"Authorization": f"Bearer {cam_token}"}, params=params)


# ── 照片打包下載（R-015）──────────────────────────────────────────
# 兩段式：登入的人先 POST 取得一條 5 分鐘內有效的簽章網址，瀏覽器再用一般連結下載。
# 不直接用帶 Authorization 的 fetch：那樣整包（可能數 GB）會先進瀏覽器記憶體。
PHOTO_ARCHIVE_URL_TTL = 300


async def check_archive_camera(cam_token: str, camera_id: int, day: str) -> None:
    """打包前先確認照片讀得到：相機不存在回 404，儲存空間讀不到回 503（不要給人一包空的 zip）。"""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await camera_photos.get_photos(client, cam_token, camera_id, start=day, end=day, limit=1)
        status = r.status_code
    except camera_photos.PhotosUnavailable:
        status = 503
    if status == 404:
        raise HTTPException(404, detail={"code": "ARCHIVE_NO_SERIAL", "message": "找不到這台相機的照片資料夾"})
    if status != 200:
        raise HTTPException(503, detail={"code": "ARCHIVE_UNAVAILABLE", "message": "暫時讀不到照片，請稍後再試"})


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
    await check_archive_camera(cam_token, camera_id, days[0])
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
