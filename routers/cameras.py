"""
Cameras proxy router - Auth Service 管理相機存取權限
所有相機 API 都經過這裡，Auth Service 負責權限控制
Camera Backend 不管權限，只負責相機操作
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from typing import Optional
import asyncio
import logging
import re
import time as _time
import httpx

from datetime import datetime
from database import get_db
from models import User, CameraAccess, Organization, TechSupportGrant
from auth import get_current_user, to_backend_role
from audit import log_action
from policies import level_allows, feature_for_write
from role_policies import role_allows
import permissions.settings as perm_settings
from permissions.gate import perm_gate
from permissions.engine import visible_camera_ids
from permissions.writes import set_ownership
from permissions.scope import (
    allowed_camera_ids, backend_token, platform_camera_token, resolve_serial, serial_from_path,
    nas_path_is_safe,
)
from permissions.actions import action_for_proxy, feature_to_action
from services.billing_v2 import (
    assert_camera_unlocked, billing_field, camera_billing_flags, get_lock_map, locked_camera_ids,
    locked_serial_in_path,
)

router = APIRouter(prefix="/cameras", tags=["cameras"])

CAMERA_BACKEND_URL = "https://user.symotus.com"
import os
CAMERA_SERVICE_KEY = os.environ.get("CAMERA_SERVICE_KEY", "")

logger = logging.getLogger(__name__)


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
    - 沒有 camera_email 的用戶無法直接存取 Camera Backend，只能透過 camera_access 看授權相機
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
    """
    取得用戶可存取的 camera_id 列表
    - symotus_admin: None（不限制，Camera Backend 自己管）
    - reseller/end_user: 只能看 camera_access 表裡授權的相機（範圍由 camera_access 統一控管；
      reseller 配對相機時 create_camera 會自動建對應 grant，見下方）
    """
    return allowed_camera_ids(db, user)   # new 模式走新規則；legacy／shadow 維持 camera_access


async def _get_admin_camera_token(user_id: int = 0) -> str:
    """取得 Camera Backend 的 admin 備用 token（granted_by 非真正擁有者時 fallback 用）。

    user_id 預設 0（讀取路徑沿用既有行為不變）。camera-delete-backend-500 雷區：
    對 CB 的寫入操作（DELETE 等）若帶假造 user_id=0 的 token 會 500——admin@timelapse.com
    在 Camera Backend 的真實 user_id 需由呼叫端（如 DELETE /cameras/{id}）查 DB
    User.camera_user_id 後傳入，避免手造 user_id=0 做寫入。"""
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


async def _try_granter_token(camera_id: int, access, current_user: "User", db: Session) -> str:
    """F-13：相機可能由非 admin 的 granter 帳號擁有。
    若該 user 對此相機有 grant（且 granter≠自己），回傳「能存取該相機」的 granter token，否則回 ""。
    優先於 admin fallback 使用，讓被分享、由真實 reseller 帳號擁有的相機可正常存取。"""
    if not (access and access.granted_by and access.granted_by != current_user.id):
        return ""
    granter = db.query(User).filter(User.id == access.granted_by).first()
    if not granter:
        return ""
    gtok = await get_camera_backend_token(granter)
    if not gtok:
        return ""
    async with httpx.AsyncClient(timeout=8) as client:
        r = await client.get(
            f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
            headers={"Authorization": f"Bearer {gtok}"},
        )
    return gtok if r.status_code == 200 else ""


async def fetch_camera_detail(camera_id: int, owner: Optional[User], admin_holder: dict) -> Optional[dict]:
    """抓相機細節並攤平成 basic_info。

    先用 owner 的 Camera Backend token；若 owner 無 token 或回非 200，
    再退回 admin token 重試。失敗回 None。

    重點：`granted_by`（owner）不一定是 Camera Backend 的真正擁有者——
    跨層轉分享時（admin → reseller A → reseller B），A 自己也只是被分享，
    用 A 的 token 取該相機會 403。授權已由 camera_access 在 DB 層把關，
    admin token 僅用於取得顯示資料，不放寬權限。
    """
    owner_token = (await get_camera_backend_token(owner)) if owner else ""
    for label in ("owner", "admin"):
        if label == "owner":
            token = owner_token
        else:
            if admin_holder.get("t") is None:
                admin_holder["t"] = await _get_admin_camera_token()
            token = admin_holder["t"]
        if not token:
            continue
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(
                    f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            if r.status_code == 200:
                raw = r.json()
                cam = raw.get("basic_info", raw)  # 攤平 detail 格式
                # 補抓電量資料（basic_info 不含電量欄位，需從 /battery 取得）
                try:
                    async with httpx.AsyncClient(timeout=5) as bc:
                        br = await bc.get(
                            f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}/battery",
                            headers={"Authorization": f"Bearer {token}"},
                        )
                    if br.status_code == 200:
                        battery_data = br.json()
                        for bk in ("last_battery_pct", "last_battery_status", "battery_updated_at"):
                            if bk in battery_data:
                                cam[bk] = battery_data[bk]
                except Exception as be:
                    logger.debug("fetch battery %s via %s token error: %s", camera_id, label, be)
                return cam
            logger.warning("fetch camera %s via %s token -> HTTP %s", camera_id, label, r.status_code)
        except Exception as e:
            logger.warning("fetch camera %s via %s token error: %s", camera_id, label, e)
    return None


_LOCKED_STRIP_FIELDS = ("ip_address", "port", "username", "device_serial_id", "serial_history",
                        "device_mac", "spark_nas_path")


@router.get("")
async def list_cameras(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取得用戶可存取的相機列表（Auth Service 控制權限）"""
    is_new = perm_settings.get_engine_mode() == "new"   # 同一請求只讀一次模式
    allowed_ids = get_allowed_camera_ids(current_user, db)
    cam_token = "" if is_new else await get_camera_backend_token(current_user)
    admin_token_holder = {"t": None}  # admin fallback token，lazy 取一次共用

    if is_new:
        # new 模式：平台 token 抓全量，再依新規則的可見範圍過濾（組織成員資格不在 camera_access，
        # 不能靠本人 token／granter 補查）。allowed_ids=None 只代表不限範圍（平台管理員）。
        plat = await platform_camera_token(db)
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{CAMERA_BACKEND_URL}/api/cameras",
                headers={"Authorization": f"Bearer {plat}"},
                params={"limit": 1000},
            )
        if resp.status_code != 200:
            raise HTTPException(resp.status_code, "Camera Backend 錯誤")
        cameras = resp.json().get("cameras", [])
        if allowed_ids is not None:
            allowed_set = set(allowed_ids)
            cameras = [c for c in cameras if c.get("id") in allowed_set]
        grants = {a.camera_id: a for a in db.query(CameraAccess).filter(
            CameraAccess.user_id == current_user.id).all()}
        for c in cameras:
            a = grants.get(c.get("id"))
            c["is_shared"] = bool(a and a.granted_by != current_user.id)
            if a:
                c["permission_level"] = a.permission_level or "photos_stream"
    elif cam_token:
        # 有 camera token：直接從 Camera Backend 拿自己的相機列表
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{CAMERA_BACKEND_URL}/api/cameras",
                headers={"Authorization": f"Bearer {cam_token}"},
            )
            if resp.status_code != 200:
                raise HTTPException(resp.status_code, "Camera Backend 錯誤")
            data = resp.json()
        cameras = data.get("cameras", [])
        # 標記為自己擁有的相機
        for c in cameras:
            c["is_shared"] = False
        # reseller 看自己的相機；如果有 allowed_ids 限制再過濾
        if allowed_ids is not None:
            cameras = [c for c in cameras if c["id"] in allowed_ids]
    else:
        # 沒有 camera token（end_user、reseller 沒有 camera_email）：
        # 走 camera_access 路徑。allowed_ids=None(reseller) 表示無自有相機，但仍可有分享相機
        cameras = []
        # 處理 end_user 的 allowed_ids 清單（從 camera_access 表得來）
        for cam_id in (allowed_ids or []):
            # 找誰 granted 這個 camera_access（granted_by = reseller/owner）
            access = db.query(CameraAccess).filter(CameraAccess.camera_id == cam_id,
                                                    CameraAccess.user_id == current_user.id).first()
            if not access:
                continue
            owner = db.query(User).filter(User.id == access.granted_by).first()
            cam_data = await fetch_camera_detail(cam_id, owner, admin_token_holder)
            if not cam_data:
                logger.warning("list_cameras: 無法取得分享相機 %s（user=%s granted_by=%s）",
                               cam_id, current_user.id, access.granted_by)
                continue
            cam_data["permission_level"] = access.permission_level or "photos_stream"
            cam_data["is_shared"] = True
            cameras.append(cam_data)

    # 額外：把 camera_access 裡的授權相機也加進來（reseller 接受邀請後）
    shared_ids = set(c.get("id") for c in cameras)
    shared_accesses = [] if is_new else db.query(CameraAccess).filter(
        CameraAccess.user_id == current_user.id
    ).all()
    for access in shared_accesses:
        if access.camera_id in shared_ids:
            continue  # 已經有了
        owner = db.query(User).filter(User.id == access.granted_by).first()
        # granted_by 不一定是 Camera Backend 真正擁有者（跨層轉分享），
        # fetch_camera_detail 會在 owner token 失敗(空或非 200)時退回 admin token 重試。
        cam_data = await fetch_camera_detail(access.camera_id, owner, admin_token_holder)
        if not cam_data:
            logger.warning("list_cameras: 無法取得分享相機 %s（user=%s granted_by=%s）",
                           access.camera_id, current_user.id, access.granted_by)
            continue
        cam_data["permission_level"] = access.permission_level or "photos_stream"
        # 自己配對的相機（granted_by == self）顯示為「我的相機」，不是「分享給我」
        cam_data["is_shared"] = (access.granted_by != current_user.id)
        cameras.append(cam_data)
        shared_ids.add(access.camera_id)

    # 計費 v2：每台附 billing 欄位（鎖定／逾期）。非管理員看鎖定相機時清掉連線資訊與 NAS 路徑，
    # 避免拿 IP 反查 go2rtc 串流名稱或 serial 組 NAS 圖片網址（spec §8.2）。
    lock_map = get_lock_map(db)
    flags = camera_billing_flags(db, current_user)
    for c in cameras:
        c["billing"] = billing_field(db, current_user, c.get("id"), lock_map, flags)
        if c["billing"]["locked"] and current_user.role != "symotus_admin":
            for k in _LOCKED_STRIP_FIELDS:
                c.pop(k, None)

    return {"cameras": cameras, "total": len(cameras)}


@router.get("/timer-status")
async def get_timer_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取得所有相機定時開關機倒數狀態"""
    is_new = perm_settings.get_engine_mode() == "new"
    allowed_ids = get_allowed_camera_ids(current_user, db)
    if is_new:
        cam_token = await platform_camera_token(db)   # 下方仍依 allowed_ids 過濾
    else:
        cam_token = await get_camera_backend_token(current_user)
        if not cam_token:
            # 無自有 token（如 reseller 未設 camera_email）：退回 admin token，
            # 下方仍會依 allowed_ids 過濾，不會洩漏非授權相機的排程。
            cam_token = await _get_admin_camera_token()
    if not cam_token:
        return {"timers": []}
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{CAMERA_BACKEND_URL}/api/cameras/timer-status",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    if resp.status_code == 200:
        data = resp.json()
        if is_new and allowed_ids is not None and not (
                isinstance(data, dict) and isinstance(data.get("cameras"), list)):
            return {"cameras": [], "total": 0}   # new 模式 fail-closed：形狀不符不透傳平台全量
        if allowed_ids is not None and isinstance(data, dict) and isinstance(data.get("cameras"), list):
            allowed_set = set(allowed_ids) - locked_camera_ids(db)
            data["cameras"] = [c for c in data["cameras"] if c.get("camera_id") in allowed_set]
            data["total"] = len(data["cameras"])
        return data
    return {"timers": []}


@router.get("/thumbnails/latest")
async def get_thumbnails(
    ids: str = "",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取得相機縮圖（驗證每個 id 的存取權限）"""
    allowed_ids = get_allowed_camera_ids(current_user, db)
    requested_ids = [int(i) for i in ids.split(",") if i.strip().isdigit()]

    # 過濾掉沒有權限的 id
    if allowed_ids is not None:
        requested_ids = [i for i in requested_ids if i in allowed_ids]
    # 計費 v2：非管理員拿不到鎖定相機的縮圖（只略過該台，不整包失敗）
    if current_user.role != "symotus_admin":
        locked = locked_camera_ids(db)
        requested_ids = [i for i in requested_ids if i not in locked]

    if not requested_ids:
        return {}

    is_new = perm_settings.get_engine_mode() == "new"
    cam_token = await platform_camera_token(db) if is_new else await get_camera_backend_token(current_user)
    # 先用自己的 backend token 拿；拿得到的是自己 backend 帳號擁有的相機
    # （new 模式是平台 token，已含全部相機，也不做下面的逐 id 補查）
    result: dict = {}
    if cam_token:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{CAMERA_BACKEND_URL}/api/cameras/thumbnails/latest",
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

    # Camera Backend 依 backend 帳號擁有權過濾：自己 token 的 200 回應會「缺漏」
    # 不屬於自己的相機（如 LINE 帳號，相機綁在 admin 名下、僅靠 camera_access 授權），
    # 所以必須逐 id 補查，不能只在整個請求失敗時才 fallback。
    missing = [] if is_new else [i for i in requested_ids if str(i) not in result]
    if missing:
        # F-3：非 admin 僅對「有 camera_access grant 的相機」允許 admin fallback
        if current_user.role == "symotus_admin":
            fb_ids = missing
        else:
            granted = {a.camera_id for a in db.query(CameraAccess).filter(
                CameraAccess.user_id == current_user.id).all()}
            fb_ids = [i for i in missing if i in granted]
        if fb_ids:
            admin_tok = await _get_admin_camera_token()
            if admin_tok:
                async with httpx.AsyncClient(timeout=15) as client:
                    fb_resp = await client.get(
                        f"{CAMERA_BACKEND_URL}/api/cameras/thumbnails/latest",
                        headers={"Authorization": f"Bearer {admin_tok}"},
                        params={"ids": ",".join(str(i) for i in fb_ids)},
                    )
                if fb_resp.status_code == 200 and fb_resp.content:
                    try:
                        fb_data = fb_resp.json()
                        if isinstance(fb_data, dict):
                            for k, v in fb_data.items():
                                result.setdefault(k, v)
                    except ValueError:
                        pass
    return result


@router.post("")
async def create_camera(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """新增/配對相機 — 角色政策 camera.create（預設 reseller／admin；管理員可在角色權限分頁調整）"""
    with perm_gate(db, current_user, "pair", None, path="POST /cameras") as g:
        if g.legacy and not role_allows(db, "camera.create", current_user):
            raise HTTPException(403, "此角色沒有「新增／配對相機」的權限")

    async def _legacy_token():
        tok = await get_camera_backend_token(current_user)
        # 若沒有自己的 token（reseller 尚未設 camera_email），用 admin fallback
        return tok or await _get_admin_camera_token()
    cam_token = await backend_token(db, current_user, _legacy_token, use_platform=not g.legacy)
    if not cam_token:
        raise HTTPException(502, "無法取得 Camera Backend token，請確認 camera_email 設定")
    body = await request.body()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            f"{CAMERA_BACKEND_URL}/api/cameras",
            headers={"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"},
            content=body,
        )
        try:
            resp_data = resp.json()
        except Exception:
            return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})

    # 自動幫 reseller 建立 camera_access（full 權限）：
    # get_allowed_camera_ids 現在對 reseller 也是靠 camera_access 控管範圍，
    # 所以無論有沒有自己的 camera_email（有自有 token 或走 admin fallback），
    # 配對成功都要建這筆 grant，否則自己剛配的相機在 list_cameras 等端點會直接消失。
    # end_user 被開放配對時同樣要建 grant，否則相機會從清單消失。
    if resp.status_code in (200, 201) and current_user.role != "symotus_admin":
        camera_id = resp_data.get("id") or resp_data.get("basic_info", {}).get("id")
        if camera_id:
            existing = db.query(CameraAccess).filter(
                CameraAccess.camera_id == camera_id,
                CameraAccess.user_id == current_user.id,
            ).first()
            if not existing:
                db.add(CameraAccess(
                    camera_id=camera_id,
                    user_id=current_user.id,
                    granted_by=current_user.id,
                    permission_level="full",
                    invitation_id=0,  # 非邀請來源（哨兵，避免撤銷連結時 NULL fallback 誤刪）
                ))
                db.commit()
            _claim_ownership_for_pairing(db, current_user, camera_id)

    return JSONResponse(status_code=resp.status_code, content=resp_data)


def _claim_ownership_for_pairing(db: Session, user: User, camera_id) -> None:
    """二房東成員配對成功後，立即把相機歸給他的組織（2026-12-11）。

    歸屬原本要等背景同步補上（commit 後至少 1 秒再全量同步）；new 模式下這段空窗內
    對新相機的設定（配對第一步寫預設方向、第二步取名字）會被閘門擋下。
    source="sync" 與同步算出的結果相同，之後同步仍可修正；已有 manual 列時 set_ownership 不覆寫。
    相機已在 Camera Backend 建好，這裡失敗只記 log、不讓配對回錯（否則使用者重試會建出重複相機）。
    """
    org_id = getattr(user, "org_id", None)
    if not org_id:
        return   # 尚未分到組織（legacy 帳號）：交給背景同步
    try:
        org = db.get(Organization, org_id)
        if org is None or org.tier != "reseller":
            return
        if set_ownership(db, int(camera_id), org.id, source="sync", by=user.id):
            db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.error("配對後設定相機歸屬失敗 camera=%s user=%s：%s", camera_id, user.id, e)


@router.get("/{camera_id:int}")  # :int 轉換器，避免 /projects 等字面路徑被當成 camera_id 而 422
async def get_camera(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取得單台相機詳情（驗證權限）"""
    with perm_gate(db, current_user, "view", camera_id, path="GET /cameras/{id}") as g:
        if g.legacy:
            allowed_ids = get_allowed_camera_ids(current_user, db)
            if allowed_ids is not None and camera_id not in allowed_ids:
                raise HTTPException(403, "無此相機的存取權限")
            assert_camera_unlocked(db, current_user, camera_id)

    # 若沒有 cam_token，試 camera_access granter 的 token（分享相機的擁有者）
    access = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id,
        CameraAccess.user_id == current_user.id,
    ).first()
    # F-3：僅當有 camera_access grant 或為 admin 時，才允許 granter/admin fallback
    allow_fallback = (access is not None) or current_user.role == "symotus_admin"

    async def _legacy_token():
        tok = await get_camera_backend_token(current_user)
        if not tok and access and access.granted_by:
            owner = db.query(User).filter(User.id == access.granted_by).first()
            if owner:
                tok = await get_camera_backend_token(owner)
        # 最後 fallback admin（僅 grant/admin）
        if not tok and allow_fallback:
            tok = await _get_admin_camera_token()
        return tok
    cam_token = await backend_token(db, current_user, _legacy_token, use_platform=not g.legacy)
    if not g.legacy:
        allow_fallback = False   # new 模式已是平台 token，不再逐層退回授權人／admin token
    if not cam_token:
        raise HTTPException(403, "無此相機的存取權限")
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    # user token 存取失敗（相機可能屬於不同 CB 帳號）：F-13 先試 granter token，再退 admin fallback（僅 grant/admin）
    if resp.status_code in (403, 404) and allow_fallback:
        gtok = await _try_granter_token(camera_id, access, current_user, db)
        if gtok:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(
                    f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
                    headers={"Authorization": f"Bearer {gtok}"},
                )
    if resp.status_code in (403, 404) and allow_fallback:
        admin_token = await _get_admin_camera_token()
        if admin_token:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(
                    f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, resp.text)
    data = resp.json()

    # 附上當前用戶的權限等級
    # 先查 camera_access（分享邀請授權）；僅「真分享」列（granted_by 非本人）以授權等級為準。
    # 自我配對列（訂閱通知自動建立）不是被分享，D6 改版後若誤標會讓擁有者在
    # 自己相機上失去串流/通知 UI——視同擁有者處理，不回其列上的等級。
    # access 已在上方查過
    if access and access.granted_by != current_user.id:
        data["my_permission"] = access.permission_level or "photos_stream"
    elif current_user.role in ("reseller", "symotus_admin"):
        data["my_permission"] = "full"  # 自己擁有的相機
    else:
        data["my_permission"] = "stream_only"

    # 計費 v2：管理員進入鎖定相機時，前端靠這個欄位顯示「僅管理員可存取」橫幅
    data["billing"] = billing_field(db, current_user, camera_id)
    return data


# ── 開機通知共用邏輯 ──────────────────────────────────────────────────────────
async def _is_following_oa(line_id: str) -> bool:
    """檢查用戶是否追蹤官方帳號。LINE API 逾時/錯誤時降級放行（回 True），
    只有明確 404 才判定未追蹤，避免暫時性失敗誤擋既有好友的訂閱（0-b）。"""
    token = os.environ.get("LINE_ACCESS_TOKEN", "")
    if not token:
        return True
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(
                f"https://api.line.me/v2/bot/profile/{line_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
        return r.status_code != 404
    except Exception:
        return True


async def _is_following_oa_any(line_accounts) -> bool:
    """通過任一已綁定 LINE 帳號即算「已加好友」（多對多下不能只看 [0]，
    遷移期常見「舊 OAuth 綁的那支沒加好友，新綁定碼加的那支才有加」）。
    找到第一個 True 就短路，避免對每支 LINE 帳號都打一次 LINE API。"""
    for acc in line_accounts:
        if await _is_following_oa(acc.line_user_id):
            return True
    return False


def _set_notify(db: Session, camera_id: int, user: User, value: bool) -> None:
    """設定某用戶對某相機的開機通知；更新所有符合列，無列則建一列（0-c/0-d）。
    建列讓 admin（原本無 camera_access 列、以全域權限收通知）也能留下退訂標記。

    C-1 修正：非 admin 且查無既有列時「不」建列——否則等於讓呼叫者對任意
    camera_id 憑空造出一筆 camera_access grant（自我授權旁路）。非 admin 無列
    本來就不會收到通知，退訂在這種情況下是 no-op。"""
    rows = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id,
        CameraAccess.user_id == user.id,
    ).all()
    if rows:
        for acc in rows:
            acc.notify_on_online = value
    elif user.role == "symotus_admin":
        db.add(CameraAccess(
            camera_id=camera_id, user_id=user.id,
            granted_by=user.id, permission_level="stream_only",
            notify_on_online=value,
            invitation_id=0,  # 非邀請來源（哨兵，避免撤銷連結時 NULL fallback 誤刪）
        ))


def _is_subscribed(db: Session, camera_id: int, user: User) -> bool:
    """判斷此用戶目前是否會收到該相機的開機通知。
    admin 預設會收（除非有明確退訂列）；其餘角色需有 notify_on_online=True 的列。"""
    rows = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id,
        CameraAccess.user_id == user.id,
    ).all()
    has_true = any(getattr(a, "notify_on_online", False) for a in rows)
    has_false = any(getattr(a, "notify_on_online", True) is False for a in rows)
    if user.role == "symotus_admin":
        return has_true or not has_false
    return has_true


@router.get("/{camera_id}/live-frame-url")
async def get_live_frame_url(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """回傳簽章過的公開即時截圖 URL（給 AI 助理/LINE 用，30 分鐘有效）
    供「看一下畫面」這類需要真正即時畫面（非 NAS 歷史照片）的請求使用
    """
    import time as _time
    from routers.public_camera import _live_frame_sig

    # 影子比對：即時截圖等同看即時畫面，對應 stream（舊規則只看可見，stream_only 也拿得到）
    with perm_gate(db, current_user, "stream", camera_id, path="GET /cameras/{id}/live-frame-url") as g:
        if g.legacy:
            allowed_ids = get_allowed_camera_ids(current_user, db)
            if allowed_ids is not None and camera_id not in allowed_ids:
                raise HTTPException(403, "無此相機的存取權限")
            assert_camera_unlocked(db, current_user, camera_id)

    exp = int(_time.time()) + 1800
    sig = _live_frame_sig(camera_id, exp)
    frontend_url = os.getenv("FRONTEND_URL", "https://admin.symotus.com")
    url = f"{frontend_url}/auth-api/cameras/public/live-frame/{camera_id}?exp={exp}&sig={sig}"
    return {"url": url}


@router.post("/{camera_id}/notify-subscribe")
async def subscribe_online_notification(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """訂閱相機開機 LINE 通知"""
    # 規格 S5：通知訂閱歸 view 動作（new 模式；shadow 也以 view 比對）
    with perm_gate(db, current_user, "view", camera_id, path="POST /cameras/{id}/notify-subscribe") as g:
        if g.legacy:
            allowed_ids = get_allowed_camera_ids(current_user, db)
            if allowed_ids is not None and camera_id not in allowed_ids:
                raise HTTPException(403, "無此相機的存取權限")
            assert_camera_unlocked(db, current_user, camera_id)

            # notify.subscribe 政策：被分享者（非自我配對）等級不足或功能停用 → 拒訂（退訂不受限）
            _acc = db.query(CameraAccess).filter(
                CameraAccess.camera_id == camera_id, CameraAccess.user_id == current_user.id,
            ).first()
            if (_acc and _acc.granted_by != current_user.id
                    and current_user.role != "symotus_admin"
                    and not level_allows(db, "notify.subscribe", _acc.permission_level)):
                raise HTTPException(403, "此操作需要更高的授權等級（notify.subscribe）")

    line_accounts = current_user.line_accounts
    if not line_accounts:
        return {"subscribed": False, "needs_line": True, "is_following": False,
                "message": "請先綁定 LINE 帳號"}
    if not await _is_following_oa_any(line_accounts):
        return {"subscribed": False, "needs_line": True, "is_following": False,
                "message": "請先加入官方 LINE 帳號以接收通知"}

    _set_notify(db, camera_id, current_user, True)
    db.commit()
    return {"subscribed": True, "is_following": True, "message": "開機時將透過 LINE 通知您"}


@router.post("/{camera_id}/notify-unsubscribe")
async def unsubscribe_online_notification(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取消相機開機 LINE 通知"""
    allowed_ids = get_allowed_camera_ids(current_user, db)
    if allowed_ids is not None and camera_id not in allowed_ids:
        raise HTTPException(403, "無此相機的存取權限")

    _set_notify(db, camera_id, current_user, False)
    db.commit()
    return {"subscribed": False, "message": "已取消開機通知"}


@router.get("/{camera_id}/notify-status")
async def get_notify_status(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查詢此相機的通知訂閱狀態"""
    if not current_user.line_accounts:
        return {"subscribed": False, "needs_line": True}
    return {"subscribed": _is_subscribed(db, camera_id, current_user)}


@router.get("/notify-settings")
async def notify_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """集中式通知設定：回傳此用戶已訂閱 / 已退訂的相機清單（P1）。
    相機名稱由前端從 /cameras 取得，這裡只回訂閱狀態，避免重複打 Camera Backend。"""
    if not current_user.line_accounts:
        return {"needs_line": True, "role": current_user.role, "subscribed": [], "suppressed": []}
    rows = db.query(CameraAccess).filter(CameraAccess.user_id == current_user.id).all()
    subscribed = sorted({a.camera_id for a in rows if getattr(a, "notify_on_online", False)})
    suppressed = sorted({a.camera_id for a in rows
                         if getattr(a, "notify_on_online", True) is False} - set(subscribed))
    return {"needs_line": False, "role": current_user.role,
            "subscribed": subscribed, "suppressed": suppressed}


@router.post("/notify-bulk")
async def notify_bulk(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """批量開/關開機通知（P1「一鍵全開/全關」）。
    body: {"subscribe": bool, "camera_ids": [int, ...]}。
    camera_ids 由前端帶入（通常為畫面上可見的相機）；會再以權限過濾。"""
    subscribe = bool(body.get("subscribe", True))
    camera_ids = [int(c) for c in (body.get("camera_ids") or [])]
    allowed_ids = get_allowed_camera_ids(current_user, db)
    if allowed_ids is not None:
        allowed_set = set(allowed_ids)
        camera_ids = [c for c in camera_ids if c in allowed_set]

    if subscribe and current_user.role != "symotus_admin":
        locked = locked_camera_ids(db)
        camera_ids = [c for c in camera_ids if c not in locked]

    if subscribe:
        line_accounts = current_user.line_accounts
        if not line_accounts:
            return {"needs_line": True, "message": "請先綁定 LINE 帳號"}
        if not await _is_following_oa_any(line_accounts):
            return {"needs_line": True, "message": "請先加入官方 LINE 帳號以接收通知"}
        # notify.subscribe 政策：略過等級不足的被分享相機（退訂不受限）
        if current_user.role != "symotus_admin":
            shared = {a.camera_id: a for a in db.query(CameraAccess).filter(
                CameraAccess.user_id == current_user.id,
                CameraAccess.granted_by != current_user.id,
            ).all()}
            camera_ids = [c for c in camera_ids
                          if c not in shared or level_allows(db, "notify.subscribe", shared[c].permission_level)]

    for cam_id in camera_ids:
        _set_notify(db, cam_id, current_user, subscribe)
    db.commit()

    rows = db.query(CameraAccess).filter(CameraAccess.user_id == current_user.id).all()
    result = sorted({a.camera_id for a in rows if getattr(a, "notify_on_online", False)})
    return {"ok": True, "subscribed": result, "count": len(camera_ids)}


@router.post("/{camera_id}/unbind")
async def unbind_camera(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    解除相機綁定：
    - reseller: 用自己的 camera token 呼叫 Camera Backend unbind
    - end_user: 只撤銷 camera_access 記錄，不動 Camera Backend
    """
    # 影子比對只看「真的解除 Camera Backend 綁定」（device）。end_user 與被分享的 reseller 只是
    # 移除自己的授權（離開相機），新規則沒有對應動作，不比對。
    _own = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id, CameraAccess.user_id == current_user.id,
    ).first()
    _leaving = current_user.role == "end_user" or bool(
        _own and _own.granted_by and _own.granted_by != current_user.id)
    # 「離開」路徑 new 模式只要求 can(view)；shadow 模式也會多記一筆 view 比對（刻意，觀察新規則）
    if _leaving:
        _gate = perm_gate(db, current_user, "view", camera_id, path="POST /cameras/{id}/unbind#leave")
    else:
        _gate = perm_gate(db, current_user, "device", camera_id, path="POST /cameras/{id}/unbind")
    with _gate as g:
        if g.legacy:
            allowed_ids = get_allowed_camera_ids(current_user, db)
            if allowed_ids is not None and camera_id not in allowed_ids:
                raise HTTPException(403, "無此相機的存取權限")
            assert_camera_unlocked(db, current_user, camera_id)

    if current_user.role == "end_user":
        # F-12：僅「完整(full)權限」帳號可解除綁定
        access = db.query(CameraAccess).filter(
            CameraAccess.camera_id == camera_id,
            CameraAccess.user_id == current_user.id,
        ).first()
        if not access:
            raise HTTPException(404, "存取權限不存在")
        if access.permission_level != "full":
            raise HTTPException(403, "需要完整(full)權限才能解除綁定")
        db.delete(access)
        db.commit()
        return {"success": True, "message": "已移除相機存取權限"}

    # reseller / symotus_admin
    access = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id,
        CameraAccess.user_id == current_user.id,
    ).first()

    # (A) 被分享下來的相機（granted_by != self）：自己不是 Camera Backend 真正擁有者，
    #     解除綁定只撤銷自己的存取，不動 Camera Backend（避免動到真正擁有者的相機）
    if access and access.granted_by and access.granted_by != current_user.id:
        db.delete(access)
        db.commit()
        return {"success": True, "message": "已移除相機存取權限"}

    # (B) 自己配對的相機（granted_by == self 或無 grant）：真正呼叫 Camera Backend unbind。
    #     token 依序：自己的 → admin fallback（涵蓋 admin-fallback 配對、無 camera_email 的情況）。
    #     admin fallback 僅作用於「自己的相機」，不放寬到他人相機。
    async def _legacy_token():
        return (await get_camera_backend_token(current_user)) or await _get_admin_camera_token()
    cam_token = await backend_token(db, current_user, _legacy_token, use_platform=not g.legacy)
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}/unbind",
            headers={"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"},
            json={},
        )
        # 自己 token 被 Camera Backend 拒（非真正擁有者）→ 用 admin fallback 再試一次
        # （new 模式已是平台 token，不重試）
        if resp.status_code == 403 and g.legacy:
            admin_tok = await _get_admin_camera_token()
            if admin_tok and admin_tok != cam_token:
                resp = await client.post(
                    f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}/unbind",
                    headers={"Authorization": f"Bearer {admin_tok}", "Content-Type": "application/json"},
                    json={},
                )
        if resp.status_code == 200:
            if not g.legacy:   # new 模式 Camera Backend 只看到平台帳號，操作者以 auth 稽核為準
                log_action(db, current_user, "camera_unbind", "camera", camera_id,
                           f"method=POST status={resp.status_code}")
                db.commit()
            if access:  # 同步清掉自己這筆 camera_access，避免殘留死記錄
                db.delete(access)
                db.commit()
            return resp.json()
        raise HTTPException(resp.status_code, resp.text)


@router.delete("/{camera_id:int}")  # 隱藏的永久刪除（前端只在 ?joseph 時顯示按鈕）
async def delete_camera(
    camera_id: int,
    confirm: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    永久刪除相機（破壞性，無法復原）。
    安全閘：
    1. 擁有者（reseller / symotus_admin，end_user 一律拒）；被分享者需政策允許（D5：預設
       full 授權）才能刪除，其餘等級（photos_stream/stream_only）一律拒。
       非 admin（reseller）的「擁有者路徑」現在還要求真的持有這台相機的 CameraAccess
       記錄，不再是「角色是 reseller 就放行任意 camera_id」（Task 3：補 admin fallback
       同時把可寫範圍收斂到 camera_access 為界）。symotus_admin 維持現行不受此限制。
    2. 需 ?confirm=true，防誤觸。
    3. token 依序：自己的真實 Camera Backend token → 借 granter token（F-13，排除自我
       授權）→ admin fallback（涵蓋無 camera_email 但持自我 grant 的擁有者）。
       admin fallback 為正式簽發 token，理論可用；仍需留意 camera-delete-backend-500
       雷區（歷史上 500 疑似源自假 user_id=0 token，非 cascade bug，真 token 沒事）——
       部署後請以此路徑實測驗證。
    4. 刪除／換機皆記 audit log（定案③配套：刪除權隨授權鏈外擴，必留稽核）。
    """
    if not confirm:
        raise HTTPException(400, "需帶 ?confirm=true 才會真正刪除")
    with perm_gate(db, current_user, "device", camera_id, path="DELETE /cameras/{id}") as g:
        if g.legacy:
            assert_camera_unlocked(db, current_user, camera_id)

        # 後面取 token、稽核都會用到 access／shared，與權限無關，兩種模式都要載入
        access = db.query(CameraAccess).filter(
            CameraAccess.camera_id == camera_id,
            CameraAccess.user_id == current_user.id,
        ).first()
        shared = bool(access and access.granted_by and access.granted_by != current_user.id)

        if g.legacy:
            # D5：被分享者需政策允許（預設 full）才能刪；擁有者路徑 reseller 現在要求持有 grant，
            # symotus_admin 維持現行（不受此限制）
            if shared:
                if not level_allows(db, "camera.delete", access.permission_level):
                    raise HTTPException(403, "此相機為他人分享，需「全功能管理」授權才能刪除")
            elif current_user.role != "symotus_admin":
                # 擁有者路徑：角色政策 camera.delete.own（預設 reseller）且持有自我 grant；admin 維持不受限
                if not role_allows(db, "camera.delete.own", current_user):
                    raise HTTPException(403, "此角色沒有「刪除自己擁有的相機」的權限")
                if access is None:
                    raise HTTPException(403, "無此相機的存取權限")

    # token：自己的 → 借 granter token（F-13，排除自我授權）→ admin fallback
    async def _legacy_token():
        tok = await get_camera_backend_token(current_user)
        if not tok:
            tok = await _try_granter_token(camera_id, access, current_user, db)
        if not tok:
            # camera-delete-backend-500 雷區：DELETE 對 CB 是寫入操作，user_id=0 的假造 token
            # 會 500。查 admin@timelapse.com 在 CB 的真實 camera_user_id（無值 fallback 1）。
            admin_user = db.query(User).filter(User.camera_email == "admin@timelapse.com").first()
            admin_camera_user_id = (admin_user.camera_user_id if admin_user and admin_user.camera_user_id else 1)
            tok = await _get_admin_camera_token(user_id=admin_camera_user_id)
        return tok
    cam_token = await backend_token(db, current_user, _legacy_token, use_platform=not g.legacy)
    if not cam_token:
        raise HTTPException(403, "無法取得可刪除此相機的有效憑證")

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.delete(
            f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    logger.warning(
        "CAMERA_DELETE user=%s role=%s camera=%s status=%s",
        current_user.id, current_user.role, camera_id, resp.status_code,
    )
    if resp.status_code not in (200, 204):
        # 2026-09-29：camera 58 被 Camera Backend 打 500，日誌只有 status 沒有內文，
        # 得靠瀏覽器 Response 分頁才看得到後端錯誤；這裡把內文（截 2000 字）一併留在日誌，
        # 方便直接轉給 Camera Backend 開發人員。
        logger.warning(
            "CAMERA_DELETE_BACKEND_ERROR camera=%s status=%s body=%s",
            camera_id, resp.status_code, (resp.text or "")[:2000],
        )
        raise HTTPException(resp.status_code, resp.text)

    log_action(db, current_user, "camera.delete", "camera", camera_id,
               f"shared={shared} granter={access.granted_by if shared else '-'} status={resp.status_code}")
    if not g.legacy:   # new 模式另記一筆統一格式的操作者稽核（Camera Backend 只看到平台帳號）
        log_action(db, current_user, "camera_delete", "camera", camera_id,
                   f"method=DELETE status={resp.status_code}")
    db.commit()

    # 清掉所有殘留的 camera_access，避免死記錄
    db.query(CameraAccess).filter(CameraAccess.camera_id == camera_id).delete()
    db.commit()
    return {"success": True, "camera_id": camera_id}


async def resolve_nas_token(db: Session, current_user: User, camera_id, feature: str = "photos.view") -> str:
    """NAS 照片用的 Camera Backend token：自己 → 授權者 → admin（F-3／F-13），並檢查被分享者的功能層級。
    camera_id 可為 None（沒指定相機的清單查詢）。照片清單、打包下載共用。"""
    if not camera_id:
        return await _resolve_nas_token(db, current_user, camera_id, feature)
    with perm_gate(db, current_user, feature_to_action(feature), int(camera_id), path=f"NAS {feature}") as g:
        async def _legacy_token():
            return await _resolve_nas_token(db, current_user, camera_id, feature, check_level=g.legacy)
        return await backend_token(db, current_user, _legacy_token, use_platform=not g.legacy)


async def _resolve_nas_token(db: Session, current_user: User, camera_id, feature: str,
                             check_level: bool = True) -> str:
    cam_token = await get_camera_backend_token(current_user)

    # F-3：此相機的 grant（決定是否允許 granter/admin fallback）
    access = None
    if camera_id:
        access = db.query(CameraAccess).filter(
            CameraAccess.user_id == current_user.id,
            CameraAccess.camera_id == int(camera_id),
        ).first()
    allow_fallback = (access is not None) or current_user.role == "symotus_admin"

    # 功能政策（photos.view／photos.download）：被分享者（非自我配對）等級不足 → 後端直接擋（不再只靠 UI 藏按鈕）
    if (check_level and access and access.granted_by != current_user.id
            and current_user.role != "symotus_admin"
            and not level_allows(db, feature, access.permission_level)):
        raise HTTPException(403, f"此操作需要更高的授權等級（{feature}）")

    # 沒有自己的 token（分享用戶）→ 用 granter 的 token
    if not cam_token and access and access.granted_by:
        owner = db.query(User).filter(User.id == access.granted_by).first()
        if owner:
            cam_token = await get_camera_backend_token(owner)

    # 仍無 token 且有 grant/admin：admin fallback（涵蓋自我 grant 但無 camera_email 的擁有者）
    if not cam_token and allow_fallback:
        cam_token = await _get_admin_camera_token()

    if not cam_token:
        raise HTTPException(502, "無法取得 Camera Backend token")

    # 預先驗證 token 是否能存取此相機，不能就換 admin token（僅 grant/admin 允許）
    if cam_token and camera_id:
        async with httpx.AsyncClient(timeout=8) as client:
            test_r = await client.get(
                f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
                headers={"Authorization": f"Bearer {cam_token}"},
            )
        if test_r.status_code in (403, 404):
            if not allow_fallback:
                raise HTTPException(403, "無此相機的存取權限")
            # F-13：先試 granter token（相機可能屬非 admin 的 granter 帳號），再退 admin token
            gtok = await _try_granter_token(int(camera_id), access, current_user, db)
            if gtok:
                cam_token = gtok
            else:
                adm_tok = await _get_admin_camera_token()
                if adm_tok:
                    cam_token = adm_tok

    return cam_token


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
    from datetime import datetime, timedelta, date as date_type

    params = dict(request.query_params)
    camera_id = params.get("camera_id")
    if camera_id:
        assert_camera_unlocked(db, current_user, int(camera_id))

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
                f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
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
                f"{CAMERA_BACKEND_URL}/api/camera/nas/images",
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
                    f"{CAMERA_BACKEND_URL}/api/camera/nas/images",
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
                    f"{CAMERA_BACKEND_URL}/api/camera/nas/images",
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
    """取出並驗證 /nas/image 的 path，回 (path, serial, is_thumb, 轉發參數)。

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
    return path, serial, is_thumb, params


async def _nas_image_new(request: Request, current_user: User, db: Session):
    """new 模式：路徑取序號 → 相機 → 新規則閘門（縮圖 view、原圖 download，含鎖機）→ 轉發。"""
    _path, serial, is_thumb, params = _nas_image_request(request)
    if serial is None:
        # 非序號版型（沒有序號的相機，如正式站 83 號）：Camera Backend 對這類相機忽略 camera_id、
        # 一律回同一個預設目錄，路徑無法可靠對到某一台相機，所以不做相機閘門，
        # 只放行可見範圍不受限的 admin 組織（與舊邏輯「非序號路徑只有 admin 能讀」一致）。
        if visible_camera_ids(db, current_user) is not None:
            raise HTTPException(404, "相機不存在")
        cam_token = await platform_camera_token(db)
    else:
        cam_id = await resolve_serial(db, serial)
        if cam_id is None:
            raise HTTPException(404, "相機不存在")
        cam_token = await _nas_image_gate(db, current_user, cam_id, is_thumb)
    from fastapi.responses import StreamingResponse
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{CAMERA_BACKEND_URL}/api/camera/nas/image",
            headers={"Authorization": f"Bearer {cam_token}"},
            params=params,
        )
        return StreamingResponse(
            content=iter([resp.content]),
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "image/jpeg"),
        )


async def _nas_image_gate(db: Session, current_user: User, cam_id: int, is_thumb: bool) -> str:
    """new 模式序號路徑的相機閘門；通過回平台 token。"""
    with perm_gate(db, current_user, "view" if is_thumb else "download", cam_id, path="GET /cameras/nas/image") as g:
        if g.legacy:   # 呼叫端讀到 new 後模式又退回 shadow：此函式沒有舊檢查，不可用平台 token
            raise HTTPException(404, "相機不存在")
        return await platform_camera_token(db)   # 此函式只在 new 模式進來，閘門通過後一律平台 token


@router.get("/nas/image")
async def nas_image(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """NAS 單張照片 proxy"""
    if perm_settings.get_engine_mode() == "new":
        return await _nas_image_new(request, current_user, db)
    path, serial, is_thumb, params = _nas_image_request(request)
    is_admin = current_user.role == "symotus_admin"
    # 計費 v2：只帶路徑，以 serial 反查是否屬於鎖定相機（serial 在暫停／結束時寫入訂閱）
    if not is_admin and locked_serial_in_path(db, path):
        raise HTTPException(403, detail={"code": "CAMERA_LOCKED", "message": "此相機服務已停用"})
    viewable: list = []
    if not is_admin:
        # 2026-12-09 hotfix：授權必須是「這張照片所屬相機」的。舊寫法只看是否持有任一筆授權，
        # 再用 granter／admin token 轉發原始 path，等於持有任一台相機授權就能讀任意 NAS 路徑。
        # D3：縮圖（相簿瀏覽/預覽）走 photos.view；原圖走 photos.download。
        # 「不可下載」的伺服器層強制點在此——stream_only 被分享者抓原圖 403。
        cam_id = await resolve_serial(db, serial) if serial else None
        if cam_id is None:
            raise HTTPException(404, "相機不存在")
        feature = "photos.view" if is_thumb else "photos.download"
        accesses = db.query(CameraAccess).filter(CameraAccess.user_id == current_user.id,
                                                 CameraAccess.camera_id == cam_id).all()
        if not accesses:
            raise HTTPException(404, "相機不存在")
        viewable = [a for a in accesses
                    if a.granted_by == current_user.id
                    or level_allows(db, feature, a.permission_level)]
        if not viewable:
            raise HTTPException(403, f"此操作需要更高的授權等級（{feature}）")
    cam_token = await get_camera_backend_token(current_user)
    # 分享用戶沒有自己的 token → 用這台相機的 granter token
    if not cam_token:
        for a in viewable:
            if a.granted_by and a.granted_by != current_user.id:
                owner = db.query(User).filter(User.id == a.granted_by).first()
                if owner:
                    cam_token = await get_camera_backend_token(owner)
                    if cam_token:
                        break
        # 仍無 token：admin fallback（非 admin 走到這裡已確認持有這台相機的可視授權）
        if not cam_token:
            cam_token = await _get_admin_camera_token()
    if not cam_token:
        raise HTTPException(502, "無法取得 Camera Backend token")
    from fastapi.responses import StreamingResponse
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{CAMERA_BACKEND_URL}/api/camera/nas/image",
            headers={"Authorization": f"Bearer {cam_token}"},
            params=params,
        )
        return StreamingResponse(
            content=iter([resp.content]),
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "image/jpeg"),
        )


# ── 照片打包下載（R-015）──────────────────────────────────────────
# 兩段式：登入的人先 POST 取得一條 5 分鐘內有效的簽章網址，瀏覽器再用一般連結下載。
# 不直接用帶 Authorization 的 fetch：那樣整包（可能數 GB）會先進瀏覽器記憶體。
PHOTO_ARCHIVE_URL_TTL = 300


async def camera_serial_for_archive(cam_token: str, camera_id: int) -> str:
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(
            f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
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

    allowed_ids = get_allowed_camera_ids(current_user, db)
    if allowed_ids is not None and camera_id not in allowed_ids:
        raise HTTPException(403, detail={"code": "CAMERA_FORBIDDEN", "message": "無此相機的存取權限"})
    assert_camera_unlocked(db, current_user, camera_id)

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


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not role_allows(db, "project.delete", current_user):
        raise HTTPException(403, "沒有刪除專案的權限")
    if current_user.role != "symotus_admin":
        # 歸屬檢查：project 內至少一台相機在自己的 allowed_ids 才准刪，避免 admin
        # fallback token 被用來刪除不相干 reseller 的 project。查不到 project 內容
        # （admin token 拿不到、或 project 底下查無相機）一律保守 403。
        allowed_ids = set(get_allowed_camera_ids(current_user, db) or [])
        pmap = await _admin_camera_project_map(await _get_admin_camera_token())
        if not (pmap.get(project_id, set()) & allowed_ids):
            raise HTTPException(403, "此專案不在你的相機授權範圍")
    cam_token = await get_camera_backend_token(current_user)
    if not cam_token:
        # camera-delete-backend-500 雷區：project DELETE 對 CB 也是寫入操作，user_id=0
        # 的假造 token 會 500。查 admin@timelapse.com 在 CB 的真實 camera_user_id
        # （無值 fallback 1），與 DELETE /cameras/{id} 同一套處理。
        admin_user = db.query(User).filter(User.camera_email == "admin@timelapse.com").first()
        admin_camera_user_id = (admin_user.camera_user_id if admin_user and admin_user.camera_user_id else 1)
        cam_token = await _get_admin_camera_token(user_id=admin_camera_user_id)
    if not cam_token:
        raise HTTPException(502, "無法取得 Camera Backend token")
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.delete(
            f"{CAMERA_BACKEND_URL}/api/projects/{project_id}",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
        try:
            return JSONResponse(status_code=resp.status_code, content=resp.json() if resp.content else {})
        except Exception:
            return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})


@router.api_route("/{camera_id:int}", methods=["PUT", "PATCH"])  # bare /cameras/{id} 寫入（如改名）
@router.api_route("/{camera_id}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_camera_api(
    camera_id: int,
    request: Request,
    path: str = "",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    通用 proxy：所有其他相機 API（設定、排程等）
    先驗證權限，再轉發到 Camera Backend
    path 為空時轉發到 /api/cameras/{id} 本體（如更新相機名稱）。
    """
    with perm_gate(db, current_user, action_for_proxy(request.method, path), camera_id,
                   path=f"{request.method} /cameras/{{id}}/{(path or '').split('/')[0]}") as g:
        if g.legacy:
            allowed_ids = get_allowed_camera_ids(current_user, db)
            if allowed_ids is not None and camera_id not in allowed_ids:
                raise HTTPException(403, "無此相機的存取權限")
            assert_camera_unlocked(db, current_user, camera_id)

        # 此相機的 camera_access grant（供 F-5 等級檢查 與 F-3 fallback 閘 共用）
        # 後面取 token 的 fallback 也要用，與權限無關，兩種模式都要載入
        access = db.query(CameraAccess).filter(
            CameraAccess.camera_id == camera_id,
            CameraAccess.user_id == current_user.id,
        ).first()
        allow_fallback = (access is not None) or current_user.role == "symotus_admin"

        # F-5：寫入類操作依 FeaturePolicy 政策檢查（預設＝原「需 full」行為）。
        # 只約束「真正的被分享者」：自我配對列（granted_by==自己，如訂閱通知時自動建立的
        # stream_only 列）視同擁有者，不降權；symotus_admin 一律豁免。
        # 路徑分流：ptz/reboot/autofocus→camera.control、空路徑→camera.rename、其餘→camera.settings。
        if (request.method not in ("GET", "HEAD") and access
                and access.granted_by != current_user.id
                and current_user.role != "symotus_admin"):
            feature = feature_for_write(path)
            # 等級檢查只在舊規則跑；new 模式由 perm_gate 判斷，但稽核是副作用，兩種模式都要寫
            if g.legacy and not level_allows(db, feature, access.permission_level):
                raise HTTPException(403, f"此操作需要更高的授權等級（{feature}）")
            if feature == "device.replace":
                # 定案③配套：被分享者執行換機/撤機必留稽核
                log_action(db, current_user, "device.replace", "camera", camera_id,
                           f"path={path} via_grant_from={access.granted_by}")
                db.commit()

        if g.legacy:
            # 縮時影片下載走 spark 代理無認證，故在列表端阻斷 job id 洩漏（D3）：
            # 低等級真被分享者連 timelapse-jobs 清單（含 job id/下載連結）都不可讀。
            if (request.method == "GET" and access
                    and access.granted_by != current_user.id
                    and current_user.role != "symotus_admin"
                    and (path or "").split("/")[0].lower().startswith("timelapse-jobs")):
                if not level_allows(db, "photos.download", access.permission_level):
                    raise HTTPException(403, "此操作需要更高的授權等級（photos.download）")

    # A3 決策（2026-07-27）：admin 不受 TechSupportGrant 限制——它是「同意記錄」而非閘門。
    # 落地方式：admin 的寫入操作若未被任何有效支援授權涵蓋，寫一筆稽核（不阻擋），
    # 讓「未經同意動了誰的相機」永遠可追溯。有涵蓋（明列相機或全相機授權）則視為已同意、不記。
    if request.method not in ("GET", "HEAD") and current_user.role == "symotus_admin":
        now = datetime.utcnow()
        grants = db.query(TechSupportGrant).filter(
            TechSupportGrant.expires_at > now,
            TechSupportGrant.revoked_at == None,  # noqa: E711
        ).all()
        covered = any(g.camera_ids is None or camera_id in (g.camera_ids or []) for g in grants)
        if not covered:
            log_action(db, current_user, "admin_write_no_grant", "camera", camera_id,
                       f"path={path or '(rename)'} method={request.method}")
            db.commit()

    async def _legacy_token():
        tok = await get_camera_backend_token(current_user)
        # 若沒有自己的 token，嘗試用 camera_access granter 的 token
        if not tok and access and access.granted_by:
            owner = db.query(User).filter(User.id == access.granted_by).first()
            if owner:
                tok = await get_camera_backend_token(owner)
        # 最後 fallback 到 admin token（僅 grant/admin）
        if not tok and allow_fallback:
            tok = await _get_admin_camera_token()
        return tok
    cam_token = await backend_token(db, current_user, _legacy_token, use_platform=not g.legacy)
    if not g.legacy:
        allow_fallback = False   # new 模式已是平台 token，403/404 不再退回授權人／admin token
    body = await request.body()
    headers = {"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"}
    target_url = f"{CAMERA_BACKEND_URL}/api/cameras/{camera_id}" + (f"/{path}" if path else "")

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.request(
            method=request.method,
            url=target_url,
            headers=headers,
            content=body,
            params=dict(request.query_params),
        )
    # user token 被拒（相機屬於不同 CB 帳號）：F-13 先試 granter token，再退 admin（僅 grant/admin）
    if resp.status_code in (403, 404) and allow_fallback:
        gtok = await _try_granter_token(camera_id, access, current_user, db)
        if gtok:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.request(
                    method=request.method,
                    url=target_url,
                    headers={"Authorization": f"Bearer {gtok}", "Content-Type": "application/json"},
                    content=body,
                    params=dict(request.query_params),
                )
    if resp.status_code in (403, 404) and allow_fallback:
        admin_tok = await _get_admin_camera_token()
        if admin_tok:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.request(
                    method=request.method,
                    url=target_url,
                    headers={"Authorization": f"Bearer {admin_tok}", "Content-Type": "application/json"},
                    content=body,
                    params=dict(request.query_params),
                )
    if not g.legacy and request.method not in ("GET", "HEAD"):
        # new 模式 Camera Backend 只看到平台帳號，真正的操作者記在 auth 稽核
        log_action(db, current_user, "camera_write", "camera", camera_id,
                   f"path={path or '(rename)'} method={request.method} status={resp.status_code}")
        db.commit()
    return JSONResponse(status_code=resp.status_code, content=resp.json() if resp.content else {})

# ── Projects proxy ─────────────────────────────────────────────────────────────

@router.get("/projects")
async def list_projects(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    is_new = perm_settings.get_engine_mode() == "new"
    allowed_ids = get_allowed_camera_ids(current_user, db)
    if is_new:
        cam_token = await platform_camera_token(db)   # 下方仍依 allowed_ids 過濾
    else:
        cam_token = await get_camera_backend_token(current_user)
        if not cam_token:
            # 無自有 token：退回 admin token，下方仍依 allowed_ids 過濾 project 清單。
            cam_token = await _get_admin_camera_token()
    if not cam_token:
        return {"projects": []}
    async with httpx.AsyncClient(timeout=15) as client:
        if is_new:
            # CB 的 /api/projects 預設 limit=20（最大 100），平台 token 看到全平台專案，
            # 過濾前必須抓完整，否則使用者的專案會被截掉。skip 迴圈抓到 total，最多 50 頁。
            projects: list = []
            for _ in range(50):
                resp = await client.get(
                    f"{CAMERA_BACKEND_URL}/api/projects",
                    headers={"Authorization": f"Bearer {cam_token}"},
                    params={"skip": len(projects), "limit": 100},
                )
                page = resp.json() if resp.status_code == 200 else None
                if not (isinstance(page, dict) and isinstance(page.get("projects"), list)):
                    return {"projects": [], "total": 0}   # fail-closed：失敗或形狀不符不透傳
                projects.extend(page["projects"])
                total = page.get("total")
                if not page["projects"] or (isinstance(total, int) and len(projects) >= total):
                    break
            data = {"projects": projects, "total": len(projects)}
        else:
            resp = await client.get(
                f"{CAMERA_BACKEND_URL}/api/projects",
                headers={"Authorization": f"Bearer {cam_token}"},
            )
            data = resp.json() if resp.status_code == 200 else None
        if data is not None:
            if allowed_ids is not None and isinstance(data, dict) and isinstance(data.get("projects"), list):
                # ProjectResponse 不含相機清單，反查 project→camera 對應後只留「至少
                # 一台相機在 allowed_ids」的 project；admin token 另抓一次（cam_token
                # 可能是 reseller 自己的 token，不能拿來查全量相機）。
                admin_tok = cam_token if is_new else await _get_admin_camera_token()
                pmap = await _admin_camera_project_map(admin_tok)
                allowed_set = set(allowed_ids)
                data["projects"] = [
                    p for p in data["projects"] if pmap.get(p.get("id"), set()) & allowed_set
                ]
                data["total"] = len(data["projects"])
            return data
    return {"projects": []}


@router.post("/projects")
async def create_project(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not role_allows(db, "project.create", current_user):
        raise HTTPException(403, "沒有建立專案的權限")
    cam_token = await get_camera_backend_token(current_user)
    # 若沒有自己的 token（reseller 尚未設 camera_email），用 admin fallback
    if not cam_token:
        cam_token = await _get_admin_camera_token()
    if not cam_token:
        raise HTTPException(502, "無法取得 Camera Backend token，請確認 camera_email 設定")
    body = await request.body()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            f"{CAMERA_BACKEND_URL}/api/projects",
            headers={"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"},
            content=body,
        )
        try:
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception:
            return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})



@router.post("/{camera_id}/prepare-timelapse")
async def prepare_timelapse_folder(
    camera_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """建立每天均勻取樣的縮時暫存資料夾，供 Spark /jobs/nas 使用"""
    import shutil, math
    from datetime import datetime as dt

    body = await request.json()
    serial_id: str = body.get("serial_id", "")
    start_date: str = body.get("start_date", "")   # YYYY-MM-DD
    end_date: str = body.get("end_date", "")
    target_secs: int = int(body.get("target_duration_secs", 0))  # 0 = 不限
    fps: int = int(body.get("fps", 30))

    if not serial_id:
        raise HTTPException(400, "serial_id 必填")

    nas_base = f"/homes/firmness/{serial_id}"
    if not os.path.isdir(nas_base):
        raise HTTPException(404, f"找不到 NAS 資料夾：{nas_base}")

    # 1. 列出日期子資料夾（YYYY-MM-DD 格式），依日期過濾
    def valid_date(d):
        try: dt.strptime(d, "%Y-%m-%d"); return True
        except: return False

    all_date_dirs = sorted([
        d for d in os.listdir(nas_base)
        if valid_date(d) and os.path.isdir(os.path.join(nas_base, d))
    ])

    if start_date: all_date_dirs = [d for d in all_date_dirs if d >= start_date]
    if end_date:   all_date_dirs = [d for d in all_date_dirs if d <= end_date]

    if not all_date_dirs:
        raise HTTPException(404, "指定範圍內沒有照片")

    # 2. 收集每天的照片列表
    image_exts = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}
    def list_images(date_dir):
        dpath = os.path.join(nas_base, date_dir)
        files = sorted([
            f for f in os.listdir(dpath)
            if os.path.splitext(f)[1].lower() in image_exts
        ])
        return [(date_dir, f) for f in files]

    photos_by_day = {d: list_images(d) for d in all_date_dirs}
    total_photos = sum(len(v) for v in photos_by_day.values())
    num_days = len(all_date_dirs)

    # 3. 計算每天分配幾 frames
    if target_secs > 0:
        total_frames = target_secs * fps
        frames_per_day = max(1, total_frames // num_days)
    else:
        # 不限制 → 直接用原始 nas_path，不建暫存
        return {
            "nas_folder": serial_id,
            "total_photos": total_photos,
            "sampled_photos": total_photos,
            "days": num_days,
            "estimated_secs": total_photos // fps,
            "temp_created": False,
        }

    # 4. 每天均勻取樣
    sampled: list[tuple[str, str]] = []
    for date_dir, photos in photos_by_day.items():
        if len(photos) <= frames_per_day:
            sampled.extend(photos)
        else:
            step = len(photos) / frames_per_day
            sampled.extend(photos[int(i * step)] for i in range(frames_per_day))

    # 5. 建暫存資料夾，複製取樣照片（重新命名確保時間順序）
    import time as _time
    job_token = f"tl_{camera_id}_{int(_time.time())}"
    temp_dir = f"/homes/firmness/{job_token}"
    os.makedirs(temp_dir, exist_ok=True)

    try:
        for idx, (date_dir, fname) in enumerate(sampled):
            src = os.path.join(nas_base, date_dir, fname)
            ext = os.path.splitext(fname)[1]
            dst = os.path.join(temp_dir, f"{idx:06d}{ext}")
            if os.path.exists(src):
                os.link(src, dst)  # hardlink 省空間
    except OSError:
        # hardlink 失敗（跨裝置）→ 用 symlink
        shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)
        for idx, (date_dir, fname) in enumerate(sampled):
            src = os.path.join(nas_base, date_dir, fname)
            ext = os.path.splitext(fname)[1]
            dst = os.path.join(temp_dir, f"{idx:06d}{ext}")
            if os.path.exists(src):
                os.symlink(src, dst)

    return {
        "nas_folder": job_token,
        "total_photos": total_photos,
        "sampled_photos": len(sampled),
        "days": num_days,
        "estimated_secs": len(sampled) // fps,
        "temp_created": True,
    }


# ── 送出前分析（precheck）輪詢代理 ──────────────────────────────────────────────
#
# 送出走通用 proxy（POST /cameras/{id}/timelapse-precheck，F-5 歸 timelapse.create），
# 但 Camera Backend 的輪詢端點是 GET /api/timelapse-prechecks/{precheck_id}，不在
# /cameras/{id}/ 底下，通用 proxy 接不到；瀏覽器又沒有 Camera Backend token，所以要
# 另開這條。precheck_id 是不可猜的 UUID，結果只有逐日張數統計，沒有 job id、影片或
# 照片連結，所以只要求登入，不再比對相機歸屬（送出時已經檢查過）。
#
# token 取法比照通用 proxy：先用自己的，沒有或被拒（相機屬於別的 CB 帳號、或當初
# 送出時就是用 admin token 送的）就退 admin token 再試一次。

precheck_router = APIRouter(tags=["cameras"])


@precheck_router.get("/timelapse-prechecks/{precheck_id}")
async def get_timelapse_precheck(
    precheck_id: str,
    current_user: User = Depends(get_current_user),
):
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", precheck_id):
        raise HTTPException(422, "precheck_id 格式不正確")
    url = f"{CAMERA_BACKEND_URL}/api/timelapse-prechecks/{precheck_id}"

    async def _fetch(tok: str) -> httpx.Response:
        async with httpx.AsyncClient(timeout=15) as client:
            return await client.get(url, headers={"Authorization": f"Bearer {tok}"})

    resp: Optional[httpx.Response] = None
    try:
        tok = await get_camera_backend_token(current_user)
        if tok:
            resp = await _fetch(tok)
        if resp is None or resp.status_code in (401, 403, 404):
            admin_tok = await _get_admin_camera_token()
            if admin_tok:
                resp = await _fetch(admin_tok)
    except httpx.HTTPError as e:
        logger.warning("timelapse-precheck poll failed id=%s: %s", precheck_id, e)
        raise HTTPException(502, "連不到相機服務，請稍後再試")
    if resp is None:
        raise HTTPException(502, "無法取得相機服務授權")
    return JSONResponse(status_code=resp.status_code, content=resp.json() if resp.content else {})
