"""
公開相機存取（無需登入）
用於「有連結即可看串流＋縮時預覽」的分享功能
"""
import httpx
import json as _json
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from database import get_db
from models import User, CameraInvitation
from services.camera_backend import get_camera_backend_token, _get_admin_camera_token, CAMERA_BACKEND_URL
from share_guard import shareable_level
from services.billing_v2 import locked_camera_ids
from services.image_proxy import stream_image
from permissions.scope import nas_path_is_safe

import hmac as _hmac, hashlib as _hashlib, time as _time
from config import settings

router = APIRouter(prefix="/cameras/public", tags=["public-camera"])

GO2RTC_BASE = "https://user.symotus.com/go2rtc"

# ── go2rtc stream 名稱解析 ────────────────────────────────────────
# go2rtc 的 stream 名稱不是固定 cam<IP第三段>：LAN 相機（192.168.N.1）才命名成 cam<N>；
# 公網 IP 相機是流水號（cam1=110.25.96.4、cam2=110.25.96.15…）跟 IP 無關。
# 硬推 cam<第三段> 會對公網 IP 相機算出不存在的串流（110.25.96.15 → cam96 → 404），
# 分享連結因此永遠播不出畫面。改由 go2rtc 設定的 source host 反查，與前端 pickStreamName 同一套規則。
import re as _re

_STREAM_RE = _re.compile(r"^\s*(cam\w+):\s*rtsp://([0-9.]+)", _re.MULTILINE)
_stream_map_cache: tuple[list[tuple[str, str]], float] | None = None  # ([(name, host)], expires_at)
_STREAM_MAP_TTL = 60.0


async def _get_stream_map() -> list[tuple[str, str]]:
    """抓 go2rtc /api/config 解析出 [(stream 名稱, source host)]，快取 60 秒。抓不到回空 list。"""
    global _stream_map_cache
    now = _time.time()
    if _stream_map_cache and _stream_map_cache[1] > now:
        return _stream_map_cache[0]
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(f"{GO2RTC_BASE}/api/config")
        pairs = _STREAM_RE.findall(resp.text) if resp.status_code == 200 else []
    except Exception:
        pairs = []
    if pairs:  # 抓失敗不覆蓋既有快取，免得一次網路抖動就讓所有相機退回硬推
        _stream_map_cache = (pairs, now + _STREAM_MAP_TTL)
    return pairs or (_stream_map_cache[0] if _stream_map_cache else [])


def _pick_stream_name(ip: str, pairs: list[tuple[str, str]]) -> str:
    """由相機 IP 對應 go2rtc stream 名稱：
    1) source host 完全相符（含公網 IP 相機，如 110.25.96.15 → cam2）
    2) 同 /24 子網且唯一相符（LAN 相機 device .100 對到 NVR .1 的 cam<N>）
    3) 退路：cam<IP第三段>（go2rtc 設定抓不到時的舊慣例）
    """
    if not ip:
        return ""
    for name, host in pairs:
        if host == ip:
            return name
    sub24 = lambda x: ".".join(x.split(".")[:3])
    matches = [name for name, host in pairs if sub24(host) == sub24(ip)]
    if len(matches) == 1:
        return matches[0]
    octets = ip.split(".")
    return f"cam{octets[2]}" if len(octets) >= 3 else ""


async def resolve_stream_name(ip: str) -> str:
    return _pick_stream_name(ip, await _get_stream_map())


async def _stream_is_live(stream_name: str) -> bool:
    """go2rtc 是 on-demand 拉流，producers/bytes_recv 不可靠；改抓一張 frame.jpeg，
    有效幀為數十 KB，裝置關機則約 5 秒後回 200 空 body。"""
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            resp = await client.get(f"{GO2RTC_BASE}/api/frame.jpeg", params={"src": stream_name})
        return resp.status_code == 200 and len(resp.content) > 1024
    except Exception:
        return False


def _live_frame_sig(camera_id: int, exp: int) -> str:
    """F-4：live-frame 簽章（HMAC-SHA256，防以 camera_id 枚舉任意相機畫面）"""
    msg = f"{camera_id}:{exp}".encode()
    return _hmac.new(settings.JWT_SECRET.encode(), msg, _hashlib.sha256).hexdigest()


async def _get_public_cam(token: str, db: Session):
    """共用：驗證公開 token，回傳 (invitation, camera_backend_token)"""
    def load():
        inv = db.query(CameraInvitation).filter(
            CameraInvitation.token == token,
            CameraInvitation.is_public == True,
        ).first()
        # 已撤銷的連結：撤銷只改 status 不刪列，修補前這裡沒檢查 → 撤銷後公開頁照樣能看
        if not inv or inv.status == "revoked":
            raise HTTPException(404, "連結無效")
        if inv.expires_at and inv.expires_at < datetime.utcnow():
            raise HTTPException(410, "連結已過期")
        # 計費 v2：公開連結的訪客等同 end_user，鎖定相機一律擋（spec §8.2）
        if inv.camera_id in locked_camera_ids(db):
            raise HTTPException(403, detail={"code": "CAMERA_LOCKED", "message": "此相機服務已停用"})

        granter = db.query(User).filter(User.id == inv.inviter_id).first()
        if not granter:
            raise HTTPException(500, "找不到分享者")
        # 子專案 1：下面一律用 admin token 取圖，所以分享者本人必須仍有這台相機的分享資格，
        # 否則對任意 camera_id 建出的公開連結會讓匿名者看到別人的相機。對外一律回「連結無效」。
        if shareable_level(db, granter, inv.camera_id) is None:
            raise HTTPException(404, "連結無效")
        return inv, granter

    inv, granter = await run_in_threadpool(load)

    # NAS 相簿根目錄由 Camera Backend 依「呼叫者帳號的 NAS home」決定，不看 camera_id：
    # 用分享者 token 會拿到該帳號的雜項資料夾（例：james → /homes/james/ipcam），
    # 公開頁因此播出別台相機的舊照片（2026-08-24 n15 分享連結回報）。
    # 一律優先用 admin token，讓路徑落回 /homes/firmness/{serial}；camera_id 仍強制取自邀請，
    # 不會因此擴大可讀範圍。admin token 取不到才退回分享者 token。
    cam_token = await _get_admin_camera_token() or await get_camera_backend_token(granter)
    if not cam_token:
        raise HTTPException(502, "無法取得相機存取權")

    return inv, cam_token


@router.get("/{token}")
async def get_public_camera_info(token: str, db: Session = Depends(get_db)):
    """取得公開分享相機資訊。D6：公開頁不含即時串流，僅縮時預覽＋相簿檢視，
    故不再回傳 stream_name/online（也省去每次開頁打 go2rtc 探活）。"""
    inv, _cam_token = await _get_public_cam(token, db)
    return {
        "camera_id": inv.camera_id,
        "camera_name": inv.camera_name or f"相機 #{inv.camera_id}",
        "permission": "preview",
    }


@router.get("/{token}/timesnap")
async def get_public_timesnap(token: str, db: Session = Depends(get_db)):
    """取得縮時排程資訊（供預覽用）"""
    inv, cam_token = await _get_public_cam(token, db)

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{CAMERA_BACKEND_URL}/api/cameras/{inv.camera_id}/timesnap",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    if resp.status_code != 200:
        return {"enable": False}
    return resp.json()


@router.get("/{token}/images")
async def get_public_nas_images(token: str, request: Request, db: Session = Depends(get_db)):
    """公開相簿/縮時預覽列表：走與登入版相同的列表核心（serial 解析＋日期資料夾掃描）。
    camera_id 一律強制取自邀請（client 不可指定其他相機）；僅放行分頁與日期區間參數。
    緣由：nas/image（單數）不支援目錄列表，舊版以 timesnap.serial 拼路徑的做法從未生效。"""
    from routers.camera_media import list_nas_images_backend
    inv, cam_token = await _get_public_cam(token, db)
    params = {"camera_id": str(inv.camera_id)}
    for k in ("limit", "offset", "start_time", "end_time"):
        v = request.query_params.get(k)
        if v is not None:
            params[k] = v
    return await list_nas_images_backend(cam_token, str(inv.camera_id), params)


# 相機照片根目錄快取（camera_id → (base_path, expires_at)）：/image 每張都要驗路徑歸屬，
# 不快取就等於每張圖多一次 Camera Backend 查詢（見 2026-08-14 連線池耗盡事故）。
#
# 2026-08-21：原本只認 /homes/firmness/{serial}/ 這一種版型，但實際 NAS 版型因帳號而異
# （例：camera_id=4 的照片在 /homes/james/ipcam/），且部分相機用 granter token 查
# /api/cameras/{id} 拿不到 serial —— 兩種情況都讓公開頁每一張圖 403，「僅預覽觀看」
# 分享連結因此全部播不出畫面。改成直接問列表核心「這台相機的照片在哪個資料夾」，
# 與 /images 端點回給前端的路徑同源，杜絕版型假設。
_SERIAL_TTL = 300.0
_serial_cache: dict[int, tuple[str, float]] = {}          # 舊名保留：其他模組/測試沿用
_base_path_cache: dict[int, tuple[str, float]] = {}


async def _camera_serial(camera_id: int, cam_token: str) -> str:
    now = _time.monotonic()
    hit = _serial_cache.get(camera_id)
    if hit and hit[1] > now:
        return hit[0]
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    if resp.status_code != 200:
        return ""
    basic = resp.json().get("basic_info", resp.json())
    serial = basic.get("device_serial_id") or basic.get("serial_id") or basic.get("serial") or ""
    if serial:
        _serial_cache[camera_id] = (serial, now + _SERIAL_TTL)
    return serial


def _json_of(resp) -> dict:
    """列表核心回的是 JSONResponse（body 為 bytes），也可能是 dict。"""
    if isinstance(resp, dict):
        return resp
    body = getattr(resp, "body", None)
    if body is None:
        return {}
    try:
        return _json.loads(body)
    except Exception:
        return {}


async def _listing_base_path(camera_id: int, cam_token: str) -> str:
    """問列表核心「這台相機的照片放在哪」，回 debug.folder_path（無尾斜線）。
    serial 版型會回 /homes/firmness/{serial}；其餘版型由 Camera Backend 決定。"""
    now = _time.monotonic()
    hit = _base_path_cache.get(camera_id)
    if hit and hit[1] > now:
        return hit[0]
    from routers.camera_media import list_nas_images_backend
    try:
        data = _json_of(await list_nas_images_backend(cam_token, str(camera_id), {"limit": "1"}))
        base = ((data.get("debug") or {}).get("folder_path") or "").rstrip("/")
    except Exception:
        base = ""
    if base:
        _base_path_cache[camera_id] = (base, now + _SERIAL_TTL)
    return base


async def _path_belongs_to_camera(camera_id: int, cam_token: str, path: str) -> tuple[bool, bool]:
    """(是否屬於本相機, 是否能判定)。

    先用 serial 版型快速判斷（便宜、命中率高）；不符再問列表核心要實際根目錄，
    避免把版型不同或 serial 查不到的相機一律當成越權。"""
    serial = await _camera_serial(camera_id, cam_token)
    if serial and path.startswith(f"/homes/firmness/{serial}/"):
        return True, True
    base = await _listing_base_path(camera_id, cam_token)
    if not base:
        return False, False
    return path.startswith(f"{base}/"), True


@router.get("/{token}/image")
async def get_public_nas_image(token: str, request: Request, db: Session = Depends(get_db)):
    """代理 NAS 圖片（公開縮時預覽與相簿放大檢視用）。
    只轉發白名單參數（path/thumbnail/limit），其餘來路參數一律丟棄。

    path 必須落在本邀請相機自己的照片根目錄下（2026-08-14 補洞：分享者名下有多台
    相機時，同一顆 granter token 對所有相機都有效，未驗歸屬等於任一公開連結可讀取
    該帳號其他相機的照片）。根目錄取自列表核心，與 /images 回給前端的路徑同源。

    thumbnail 由呼叫端決定（預設 true）：2026-08-14 產品決議——公開頁的相簿放大檢視
    顯示原圖。「不可下載」自此僅指不提供下載按鈕與批次取檔入口（UI 層），
    非伺服器層阻擋，spec 誠實邊界已同步更新。"""
    inv, cam_token = await _get_public_cam(token, db)

    path = request.query_params.get("path")
    if not path:
        raise HTTPException(400, "缺少 path 參數")
    # 前綴比對擋不住 ../ 回上層；連同 %2e%2e 等編碼寫法、反斜線一併擋（與登入版 /nas/image 同一套檢查）
    if ".." in path or not nas_path_is_safe(path):
        raise HTTPException(403, "此連結無權存取該路徑")

    belongs, decided = await _path_belongs_to_camera(inv.camera_id, cam_token, path)
    if not decided:
        # 查不出根目錄是後端/網路問題，不是越權；回 403 會讓前端誤判成「連結無效」
        raise HTTPException(503, "暫時無法驗證圖片路徑，請稍後再試")
    if not belongs:
        raise HTTPException(403, "此連結無權存取該路徑")

    thumb = request.query_params.get("thumbnail")
    params = {"path": path, "thumbnail": "true" if thumb is None else thumb}
    limit = request.query_params.get("limit")
    if limit is not None:
        params["limit"] = limit

    await run_in_threadpool(db.close)   # 傳圖期間不佔用資料庫連線
    resp = await stream_image(f"{CAMERA_BACKEND_URL}/api/camera/nas/image",
                              headers={"Authorization": f"Bearer {cam_token}"}, params=params)
    if resp.status_code != 200:
        await resp.background()
        raise HTTPException(resp.status_code, "圖片無法取得")
    return resp

import secrets as _secrets
import asyncio as _asyncio
from datetime import datetime as _dt

# In-memory 臨時圖片快取（60 秒有效）
_temp_image_cache: dict[str, tuple[bytes, str, float]] = {}  # token → (data, content_type, expires_at)

async def _store_temp_image(data: bytes, content_type: str, ttl: float = 60) -> str:
    """存入快取，回傳 token（預設 60 秒有效）。
    LINE 推圖時 LINE 伺服器會分別抓 originalContentUrl 與 previewImageUrl 且可能重試，
    歷史照片用較長 ttl（如 300 秒）較穩。"""
    token = _secrets.token_urlsafe(16)
    expires = _asyncio.get_event_loop().time() + ttl
    _temp_image_cache[token] = (data, content_type, expires)
    # 清理過期
    now = _asyncio.get_event_loop().time()
    expired = [k for k, (_, _, exp) in _temp_image_cache.items() if exp < now]
    for k in expired:
        del _temp_image_cache[k]
    return token


@router.get("/temp-image/{token}")
async def serve_temp_image(token: str):
    """公開端點：給 LINE 存取臨時圖片（60 秒有效）"""
    from fastapi.responses import Response
    entry = _temp_image_cache.get(token)
    if not entry:
        raise HTTPException(404, "圖片已過期或不存在")
    data, content_type, expires = entry
    import asyncio
    if asyncio.get_event_loop().time() > expires:
        del _temp_image_cache[token]
        raise HTTPException(410, "圖片已過期")
    return Response(content=data, media_type=content_type)


# ── 照片打包下載（R-015）──────────────────────────────────────────
# 網址由 POST /cameras/{id}/photo-archive 簽發。簽章綁定相機、使用者、日期與期限；
# 下載時重新用該使用者的身分走一次權限與鎖機檢查，簽發後被停用或撤銷授權的人下載不了。
PHOTO_ARCHIVE_MAX_CONCURRENT = 2
_photo_archive_active = 0


def photo_archive_busy() -> bool:
    """同時打包數已滿。取連結時先看一次，讓前端能直接提示；真正的上限仍在下載端點把關。"""
    return _photo_archive_active >= PHOTO_ARCHIVE_MAX_CONCURRENT


def photo_archive_sig(camera_id: int, user_id: int, start: str, end: str, exp: int) -> str:
    msg = f"photo-archive:{camera_id}:{user_id}:{start}:{end}:{exp}".encode()
    return _hmac.new(settings.JWT_SECRET.encode(), msg, _hashlib.sha256).hexdigest()


@router.get("/photo-archive/zip")  # 兩段路徑：單段會被上面的 /{token} 先接走
async def download_photo_archive(
    camera_id: int, start: str, end: str, uid: int, exp: int = 0, sig: str = "",
    db: Session = Depends(get_db),
):
    """串流回傳照片壓縮檔（不壓縮、邊抓邊送）。"""
    global _photo_archive_active
    from routers.camera_media import camera_serial_for_archive, resolve_nas_token
    from services.camera_backend import get_allowed_camera_ids
    from services.billing_v2 import assert_camera_unlocked
    from services.photo_archive import ArchiveRangeError, parse_range, stream_zip

    if (not sig or exp < int(_time.time())
            or not _hmac.compare_digest(sig, photo_archive_sig(camera_id, uid, start, end, exp))):
        raise HTTPException(403, detail={"code": "ARCHIVE_LINK_EXPIRED", "message": "下載連結無效或已過期，請回到頁面重新下載"})
    try:
        days = parse_range(start, end)
    except ArchiveRangeError as e:
        raise HTTPException(400, detail={"code": e.code, "message": e.message})

    def load_user():
        user = db.query(User).filter(User.id == uid).first()
        if not user or not user.is_active:
            raise HTTPException(403, detail={"code": "ARCHIVE_LINK_EXPIRED", "message": "下載連結無效或已過期，請回到頁面重新下載"})
        allowed_ids = get_allowed_camera_ids(user, db)
        if allowed_ids is not None and camera_id not in allowed_ids:
            raise HTTPException(403, detail={"code": "CAMERA_FORBIDDEN", "message": "無此相機的存取權限"})
        assert_camera_unlocked(db, user, camera_id)
        return user

    user = await run_in_threadpool(load_user)

    cam_token = await resolve_nas_token(db, user, camera_id, "photos.download")
    serial = await camera_serial_for_archive(cam_token, camera_id)
    if not serial:
        raise HTTPException(404, detail={"code": "ARCHIVE_NO_SERIAL", "message": "找不到這台相機的照片資料夾"})

    if _photo_archive_active >= PHOTO_ARCHIVE_MAX_CONCURRENT:
        raise HTTPException(429, detail={"code": "ARCHIVE_BUSY", "message": "目前有其他人在打包下載，請稍後再試"})

    base_path = f"/homes/firmness/{serial}"
    headers = {"Authorization": f"Bearer {cam_token}"}
    client = httpx.AsyncClient(timeout=30)

    async def list_day(day: str) -> list[dict]:
        # Camera Backend 一次最多回 30 筆，超過回空，要分頁
        out: list[dict] = []
        offset = 0
        while True:
            try:
                r = await client.get(
                    f"{CAMERA_BACKEND_URL}/api/camera/nas/images", headers=headers,
                    params={"camera_id": camera_id, "folder_path": f"{base_path}/{day}", "limit": 30, "offset": offset},
                )
            except httpx.HTTPError:
                break
            if r.status_code != 200:
                break
            files = (r.json().get("data") or {}).get("files") or []
            # 只收這台相機自己資料夾底下的路徑：後端回來的 path 不直接信任
            out.extend(f for f in files if str(f.get("path", "")).startswith(f"{base_path}/"))
            offset += len(files)
            if len(files) < 30:
                break
        return out

    async def fetch_photo(path: str):
        for _ in range(2):
            try:
                r = await client.get(
                    f"{CAMERA_BACKEND_URL}/api/camera/nas/image", headers=headers, params={"path": path},
                )
                if r.status_code == 200 and r.content:
                    return r.content
            except httpx.HTTPError:
                pass
        return None

    async def body():
        global _photo_archive_active
        _photo_archive_active += 1
        try:
            async for chunk in stream_zip(days, list_day, fetch_photo):
                yield chunk
        finally:
            _photo_archive_active -= 1
            await client.aclose()

    await run_in_threadpool(db.close)   # 打包可能要幾分鐘，期間不佔用資料庫連線
    filename = f"photos_{serial}_{days[0]}_{days[-1]}.zip" if days[0] != days[-1] else f"photos_{serial}_{days[0]}.zip"
    return StreamingResponse(
        body(), media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",   # nginx 不要先緩衝整包
        },
    )


@router.get("/live-frame/{camera_id}")
async def live_camera_frame(camera_id: int, exp: int = 0, sig: str = "", db: Session = Depends(get_db)):
    """直接從 go2rtc 取即時截圖，供 LINE 使用（公開但需簽章）。
    F-4：必須帶有效 exp+sig（由 line_webhook 預簽），否則 403，杜絕以 camera_id 枚舉任意相機畫面。"""
    from fastapi.responses import Response
    if not sig or exp < int(_time.time()) or not _hmac.compare_digest(sig, _live_frame_sig(camera_id, exp)):
        raise HTTPException(403, "連結無效或已過期")
    # 計費 v2：簽章網址不帶身分，鎖定期間一律擋（含鎖定前已簽發、30 分鐘內未過期的網址）
    if camera_id in await run_in_threadpool(locked_camera_ids, db):
        raise HTTPException(403, detail={"code": "CAMERA_LOCKED", "message": "此相機服務已停用"})
    # 查 camera ip 推導 stream name
    import httpx as _httpx
    from models import User

    # 用 admin token 查 camera ip
    admin_tok = await _get_admin_camera_token()

    stream_name = None
    if admin_tok:
        async with _httpx.AsyncClient(timeout=8) as cl:
            cr = await cl.get(f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
                headers={"Authorization": f"Bearer {admin_tok}"})
        if cr.status_code == 200:
            info = cr.json(); basic = info.get("basic_info", info)
            ip = basic.get("ip_address", "")
            # 同上：公網 IP 相機不能硬推 cam<第三段>，否則 LINE 即時截圖也會抓到不存在的串流
            stream_name = await resolve_stream_name(ip) or None
    
    if not stream_name:
        raise HTTPException(404, "找不到串流")
    
    # 從 go2rtc 取即時截圖
    async with _httpx.AsyncClient(timeout=15) as cl:
        gr = await cl.get(f"{GO2RTC_BASE}/api/frame.jpeg", params={"src": stream_name})
    
    if gr.status_code != 200 or not gr.content:
        raise HTTPException(503, "相機目前無串流")
    
    return Response(
        content=gr.content,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache", "Content-Length": str(len(gr.content))}
    )
