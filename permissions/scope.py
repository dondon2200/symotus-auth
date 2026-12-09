"""可見範圍與序號反查（子專案 3 §4）。

序號 → 相機的資料來源調查（Task 4 Step 1）結論：
- auth 資料庫只有 `billing_subscriptions_v2.camera_serial`，且只有建過訂閱的相機才有，
  正式站大多數相機沒有訂閱，所以不是完整對應。
- `timelapse_jobs.serial_id` 是前端帶來的任務快照，同樣不完整。
- 因此 `serial_to_camera_id` 先查 5 分鐘快取（來源：Camera Backend 以平台 token 取得的
  `/api/cameras` 清單，欄位 `device_serial_id` → `id`），快取沒有再退到訂閱表。
  清單取不到時不丟錯，視為查無此相機（呼叫端回 404）。
"""
import logging
import re
import time
from typing import Optional

import httpx
from sqlalchemy.orm import Session

import permissions.settings as perm_settings
from models import BillingSubscriptionV2, CameraAccess, User
from permissions.engine import visible_camera_ids

logger = logging.getLogger(__name__)

SERIAL_CACHE_TTL = 300
SERIAL_MISS_RETRY = 30     # 新相機剛建立時，查不到的序號最多每 30 秒重抓一次
_serial_cache: dict = {"map": {}, "at": 0.0}
_PATH_RE = re.compile(r"/homes/firmness/([^/]+)/")


def invalidate_serial_cache() -> None:
    _serial_cache["map"], _serial_cache["at"] = {}, 0.0


def allowed_camera_ids(db: Session, user: User) -> Optional[list]:
    """用戶可見的 camera_id 列表；None＝不限。new 模式用新規則，legacy／shadow 用 camera_access。"""
    if perm_settings.get_engine_mode() == "new":
        ids = visible_camera_ids(db, user)
        return None if ids is None else sorted(ids)
    if user.role == "symotus_admin":
        return None
    return [a.camera_id for a in db.query(CameraAccess).filter(CameraAccess.user_id == user.id).all()]


def serial_from_path(path: str) -> Optional[str]:
    """NAS 路徑 /homes/firmness/{serial}/... 取出序號。"""
    m = _PATH_RE.search(f"{path or ''}/")
    return m.group(1) if m else None


async def _fetch_camera_list() -> list:
    """以平台 token 取 Camera Backend 完整相機清單；失敗回空清單。"""
    import routers.cameras as cameras_mod   # 延後匯入，避免循環
    tok = await cameras_mod._get_admin_camera_token()
    if not tok:
        return []
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(f"{cameras_mod.CAMERA_BACKEND_URL}/api/cameras",
                                    headers={"Authorization": f"Bearer {tok}"},
                                    params={"limit": 1000})
        if resp.status_code != 200:
            logger.warning("scope: 取相機清單回 %s", resp.status_code)
            return []
        return resp.json().get("cameras", []) or []
    except Exception as e:  # noqa: BLE001
        logger.warning("scope: 取相機清單失敗：%s", e)
        return []


async def _refresh_serial_cache() -> None:
    cams = await _fetch_camera_list()
    if not cams:
        return
    _serial_cache["map"] = {str(c["device_serial_id"]).strip(): int(c["id"])
                            for c in cams if c.get("device_serial_id") and c.get("id") is not None}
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


async def resolve_serial(db: Session, serial: str) -> Optional[int]:
    """序號 → camera_id；快取過期、或查不到且距上次抓取超過 30 秒時，重抓一次相機清單。"""
    age = time.time() - _serial_cache["at"]
    if age > SERIAL_CACHE_TTL or (serial_to_camera_id(db, serial) is None and age > SERIAL_MISS_RETRY):
        await _refresh_serial_cache()
    return serial_to_camera_id(db, serial)
