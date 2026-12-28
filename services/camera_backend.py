"""與 Camera Backend（外部黑箱）的往來：換 token 與快取、取相機細節。

權限不在這裡判斷，由呼叫端的 router 負責。"""
import logging
import os
import time as _time
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from auth import to_backend_role
from models import User
from permissions.scope import allowed_camera_ids

logger = logging.getLogger(__name__)

CAMERA_BACKEND_URL = "https://user.symotus.com"
CAMERA_SERVICE_KEY = os.environ.get("CAMERA_SERVICE_KEY", "")


# Camera Backend token 快取：(camera_email, backend_role) → (token, expires_at)
# 緣由：每張圖片代理都會換一次 token，公開頁縮時預載一次要抓上百張，
# 等量的 token 簽發打爆連線池，服務會被拖到 unhealthy（2026-08-14 事故）。
_CAM_TOKEN_TTL = 300.0
_cam_token_cache: dict[tuple[str, str], tuple[str, float]] = {}


async def get_camera_backend_token(user: User) -> str:
    """取得 Camera Backend token（同帳號 5 分鐘內共用同一顆）
    安全原則：
    - 必須有 camera_email 才能換 token（代表該帳號有在 Camera Backend 配對過相機）
    - LINE 自動合成的 camera_email（line_xxx@symotus.com）Camera Backend 會自動建立帳號，正常換 token
    - 沒有 camera_email 的用戶沒有 Camera Backend 帳號
    - 例外：symotus_admin 沒有 camera_email 時免手動綁定，自動以 admin@timelapse.com
      身分換 token（見 memory「symotus_admin needs camera_email」），免去手改 DB。
      user_id 用真實 camera_user_id（未設時 fallback 1；0 在 Camera Backend 不是合法
      的 camera_user_id，只是「不驗 user_id、純用 email 查帳號」的暗號，不可誤用於
      這條路徑），不可用 0——這顆 token 也會被 DELETE 等寫入路徑共用，假造 user_id=0
      做寫入會被 Camera Backend 打 500（camera-delete-backend-500 雷區）。
    - 有 camera_email 的帳號若 DB 也有真實 camera_user_id（目前只有綁 admin@timelapse.com
      的 admin），同樣帶真實 uid；綁 admin@timelapse.com 但未設 uid 時 fallback 1。
      其他一般帳號仍送 user_id=0 純用 email 查（讀寫皆沿用既有行為）。
    - 快取鍵含 role 與 uid：同帳號換角色不會拿到舊權限的 token；同 email+role 但
      不同 camera_user_id（例如多個無 email 的 admin 各自 fallback 到不同 uid）不會
      互撞拿到彼此的 token——那樣寫入時會帶錯 uid，重現 user_id 不一致的 500 雷區。
    """
    if user.camera_email:
        email, role = user.camera_email, to_backend_role(user.role)
        # 有真實 camera_user_id 就帶上（目前只有手動/migration 綁 admin@timelapse.com 的
        # admin 帳號有值）；綁 admin@timelapse.com 但未設時比照下方免綁定路徑 fallback 1。
        # 其他帳號維持 0（純用 email 查）。2026-09-29 事故：綁 admin@timelapse.com 的
        # admin 走這條拿到 user_id=0 的 token 去 DELETE /api/cameras/58 被 CB 打 500，
        # 正是 camera-delete-backend-500 雷區；免綁定 fallback 路徑反而沒事。
        if user.camera_user_id:
            uid = user.camera_user_id
        elif email == "admin@timelapse.com":
            uid = 1
        else:
            uid = 0
    elif user.role == "symotus_admin":
        email, role, uid = "admin@timelapse.com", "admin", (user.camera_user_id or 1)
    else:
        return ""  # 沒有 camera_email = 沒有 Camera Backend 帳號，不給 token

    key = (email, role, uid)
    now = _time.monotonic()
    hit = _cam_token_cache.get(key)
    if hit and hit[1] > now:
        return hit[0]

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{CAMERA_BACKEND_URL}/internal/auth/token",
            headers={"x-service-key": CAMERA_SERVICE_KEY},
            json={"user_id": uid, "email": email, "role": role},
        )
        if resp.status_code == 200:
            token = resp.json().get("access_token", "")
            if token:
                _cam_token_cache[key] = (token, now + _CAM_TOKEN_TTL)
                # 順手清掉過期項，避免長期累積
                for k in [k for k, (_, exp) in _cam_token_cache.items() if exp <= now]:
                    _cam_token_cache.pop(k, None)
            return token
    return ""


def get_allowed_camera_ids(user: User, db: Session) -> Optional[list[int]]:
    """帳號看得到的 camera_id；None＝不限（平台成員）。"""
    return allowed_camera_ids(db, user)


async def _get_admin_camera_token(user_id: int = 0) -> str:
    """取得 Camera Backend 的 admin token（唯讀查詢用；寫入請用 permissions.scope.platform_camera_token）。

    user_id 預設 0，只能讀：對 Camera Backend 的寫入帶 user_id=0 會 500。"""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{CAMERA_BACKEND_URL}/internal/auth/token",
                headers={"x-service-key": CAMERA_SERVICE_KEY},
                json={"user_id": user_id, "email": "admin@timelapse.com", "role": "admin"},
            )
            return r.json().get("access_token", "") if r.status_code == 200 else ""
    except Exception as e:
        logger.warning("admin fallback token 取得失敗: %s", e)
        return ""


async def _admin_camera_project_map(admin_tok: str) -> dict[int, set[int]]:
    """用 admin token 取得完整相機清單，回傳 {project_id: {camera_id, ...}}。

    緣由：CB 的 `GET /api/projects`（ProjectResponse）不含相機清單，只能反查
    `GET /api/cameras` 各相機的 `project_id` 欄位來重建 project→camera 對應，
    供 timer-status/projects 的靜默降級回應過濾、與 DELETE project 的歸屬檢查共用。
    受 `/api/cameras` 分頁限制（單次抓 1000 筆），相機總數若超過此上限會有遺漏風險。"""
    mapping: dict[int, set[int]] = {}
    if not admin_tok:
        return mapping
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{CAMERA_BACKEND_URL}/api/cameras",
                headers={"Authorization": f"Bearer {admin_tok}"},
                params={"limit": 1000},
            )
        if resp.status_code == 200:
            for c in resp.json().get("cameras", []):
                pid, cid = c.get("project_id"), c.get("id")
                if pid is not None and cid is not None:
                    mapping.setdefault(pid, set()).add(cid)
    except Exception as e:
        logger.warning("admin_camera_project_map 取得失敗: %s", e)
    return mapping
