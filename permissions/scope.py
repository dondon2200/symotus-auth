"""可見範圍與序號反查（子專案 3 §4）。

序號 → 相機的資料來源調查（Task 4 Step 1）結論：
- auth 資料庫只有 `billing_subscriptions_v2.camera_serial`，且只有建過訂閱的相機才有，
  正式站大多數相機沒有訂閱，所以不是完整對應。
- `timelapse_jobs.serial_id` 是前端帶來的任務快照，同樣不完整。
- 因此 `serial_to_camera_id` 先查 5 分鐘快取（來源：Camera Backend 以平台 token 取得的
  `/api/cameras` 清單，欄位 `device_serial_id` → `id`），快取沒有再退到訂閱表。
  清單取不到時不丟錯，視為查無此相機（呼叫端回 404）。
"""
import asyncio
import logging
import re
import time
from urllib.parse import unquote
from typing import Optional

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

import permissions.settings as perm_settings
from models import BillingSubscriptionV2, CameraAccess, User
from permissions.engine import visible_camera_ids

logger = logging.getLogger(__name__)

SERIAL_CACHE_TTL = 300
SERIAL_MISS_RETRY = 30     # 新相機剛建立時，查不到的序號最多每 30 秒重抓一次
_serial_cache: dict = {"map": {}, "at": 0.0, "tried": 0.0}
_refresh_lock: Optional[asyncio.Lock] = None   # 延後建立，避免綁到別的 event loop
_refresh_lock_loop = None
_PATH_RE = re.compile(r"^/homes/firmness/([^/]+)/")


def invalidate_serial_cache() -> None:
    _serial_cache["map"], _serial_cache["at"], _serial_cache["tried"] = {}, 0.0, 0.0


def allowed_camera_ids(db: Session, user: User) -> Optional[list]:
    """用戶可見的 camera_id 列表；None＝不限。new 模式用新規則，legacy／shadow 用 camera_access。"""
    if perm_settings.get_engine_mode() == "new":
        ids = visible_camera_ids(db, user)
        return None if ids is None else sorted(ids)
    if user.role == "symotus_admin":
        return None
    return [a.camera_id for a in db.query(CameraAccess).filter(CameraAccess.user_id == user.id).all()]


def nas_path_is_safe(path: str) -> bool:
    """NAS 路徑沒有跳目錄的寫法：任一段是 . 或 ..、含反斜線，連同反覆 URL 解碼後的結果都要通過。
    原始路徑會整串轉給 Camera Backend，「閘門判斷的目錄」必須就是「後端實際讀的目錄」。"""
    raw = path or ""
    if not raw.startswith("/"):
        return False
    forms, cur = [raw], raw
    for _ in range(5):                       # 多重編碼（%252e）逐層解開
        nxt = unquote(cur)
        if nxt == cur:
            break
        forms.append(nxt)
        cur = nxt
    else:
        return False                         # 解了五層還在變，視為惡意
    return not any("\\" in f or any(seg in (".", "..") for seg in f.split("/")) for f in forms)


def serial_from_path(path: str) -> Optional[str]:
    """NAS 路徑 /homes/firmness/{serial}/... 取出序號；路徑不安全或不是序號版型時回 None（呼叫端回 404）。
    錨定在開頭，並要求 nas_path_is_safe。"""
    raw = path or ""
    if not nas_path_is_safe(raw):
        return None
    m = _PATH_RE.match(raw)
    if not m or "%" in m.group(1):
        return None
    return m.group(1)


async def _fetch_camera_list() -> Optional[list]:
    """以平台 token 取 Camera Backend 完整相機清單；失敗回 None。"""
    import routers.cameras as cameras_mod   # 延後匯入，避免循環
    tok = await cameras_mod._get_admin_camera_token()
    if not tok:
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(f"{cameras_mod.CAMERA_BACKEND_URL}/api/cameras",
                                    headers={"Authorization": f"Bearer {tok}"},
                                    params={"limit": 1000})
        if resp.status_code != 200:
            logger.warning("scope: 取相機清單回 %s", resp.status_code)
            return None
        return resp.json().get("cameras", []) or []
    except Exception as e:  # noqa: BLE001
        logger.warning("scope: 取相機清單失敗：%s", e)
        return None


def _get_lock() -> asyncio.Lock:
    global _refresh_lock, _refresh_lock_loop
    loop = asyncio.get_running_loop()
    if _refresh_lock is None or _refresh_lock_loop is not loop:
        _refresh_lock, _refresh_lock_loop = asyncio.Lock(), loop
    return _refresh_lock


async def _refresh_serial_cache() -> None:
    cams = await _fetch_camera_list()
    _serial_cache["tried"] = time.time()
    if not cams:                              # 失敗或空清單：不覆蓋既有快取
        return
    new_map: dict = {}
    for c in cams:
        if not c.get("device_serial_id") or c.get("id") is None:
            continue
        s, cid = str(c["device_serial_id"]).strip(), int(c["id"])
        if s in new_map and new_map[s] != cid:
            logger.warning("scope: 序號 %s 對到多台相機（%s、%s），取先出現者", s, new_map[s], cid)
            continue
        new_map[s] = cid
    _serial_cache["map"] = new_map
    _serial_cache["at"] = time.time()


def serial_to_camera_id(db: Session, serial: str) -> Optional[int]:
    """只查現有資料（快取 → 訂閱表），不連外。"""
    serial = (serial or "").strip()
    if not serial:
        return None
    cid = _serial_cache["map"].get(serial)
    if cid is not None:
        return cid
    sub = db.query(BillingSubscriptionV2).filter(BillingSubscriptionV2.camera_serial == serial).first()
    return sub.camera_id if sub else None


def _needs_refresh(db: Session, serial: str) -> bool:
    now = time.time()
    if now - _serial_cache["tried"] < SERIAL_MISS_RETRY:      # 剛抓過（含失敗）：退避
        return False
    if now - _serial_cache["at"] > SERIAL_CACHE_TTL:
        return True
    return serial_to_camera_id(db, serial) is None


async def resolve_serial(db: Session, serial: str) -> Optional[int]:
    """序號 → camera_id；快取過期、或查不到時重抓相機清單。
    同時多個請求只抓一次（進鎖後再檢查）；任何一次嘗試後 30 秒內不再重抓，失敗也一樣。"""
    if _needs_refresh(db, serial):
        async with _get_lock():
            if _needs_refresh(db, serial):
                await _refresh_serial_cache()
    return serial_to_camera_id(db, serial)


async def platform_camera_token(db: Session) -> str:
    """平台帳號 admin@timelapse.com 的 Camera Backend token，帶真實 camera_user_id。

    不可用 user_id=0：Camera Backend 對寫入帶 0 的 token 會 500（camera-delete-backend-500 雷區）。
    找不到平台帳號或 camera_user_id 為空／0 時 fallback 1（並記警告）；
    換不到 token 或連線失敗一律丟 502，絕不退回 0。"""
    import routers.cameras as cameras_mod   # 延後匯入，避免循環
    admin = db.query(User).filter(User.camera_email == "admin@timelapse.com",
                                  User.camera_user_id.isnot(None)).first()
    uid = admin.camera_user_id if admin else None
    if not uid:
        logger.warning("scope: 找不到 admin@timelapse.com 的 camera_user_id，平台 token 改用 1")
        uid = 1
    try:
        # 暫時物件只用來帶參數，不加入 session
        tok = await cameras_mod.get_camera_backend_token(
            User(role="symotus_admin", camera_email="admin@timelapse.com", camera_user_id=uid))
    except Exception as e:  # noqa: BLE001
        logger.warning("scope: 取平台 token 失敗：%s", e)
        raise HTTPException(502, "無法取得平台 Camera Backend token（連線失敗）")
    if not tok:
        raise HTTPException(502, "無法取得平台 Camera Backend token（請確認 admin@timelapse.com 帳號與 camera_user_id）")
    return tok


async def backend_token(db: Session, user: User, legacy, use_platform: bool) -> str:
    """閘門通過後取 Camera Backend token。use_platform 由呼叫端依閘門結果傳入（not g.legacy），
    不在這裡再讀一次模式，避免「new 閘門＋legacy token」。
    use_platform 為真一律用平台 token（不呼叫 legacy）；否則呼叫原本的找法 legacy()（零參數協程函式）。"""
    if use_platform:
        return await platform_camera_token(db)
    return await legacy()
