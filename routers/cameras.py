"""相機代理：列表、配對、解綁、刪除，以及 /{camera_id}/{path} 通用代理。

Camera Backend 不管權限，只負責相機操作；權限在這裡判斷。
這個 router 有通用代理路由，main.py 必須最後才掛它。"""
import logging
import re
from datetime import datetime
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from audit import log_action
from auth import get_current_user
from database import get_db
from models import Organization, TechSupportGrant, User
from permissions.actions import action_for_proxy
from permissions.engine import camera_relation, member_actions, relations_map
from permissions.gate import require_perm
from permissions.scope import platform_camera_token
from permissions.writes import (
    active_grant, active_guest_grant, purge_camera, revoke_grant, revoke_guest, set_ownership, transfer_ownership,
)
from services import camera_backend
from services.notify_prefs import default_on
from services.billing_v2 import billing_field, camera_billing_flags, get_lock_map

router = APIRouter(prefix="/cameras", tags=["cameras"])
logger = logging.getLogger(__name__)

_LOCKED_STRIP_FIELDS = ("ip_address", "port", "username", "device_serial_id", "serial_history",
                        "device_mac", "spark_nas_path")


@router.get("")
async def list_cameras(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取得用戶可存取的相機列表（Auth Service 控制權限）"""
    # 平台 token 抓全量，再依可見範圍過濾；allowed_ids=None 代表不限（平台成員）
    allowed_ids = await run_in_threadpool(camera_backend.get_allowed_camera_ids, current_user, db)
    plat = await platform_camera_token(db)
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras",
            headers={"Authorization": f"Bearer {plat}"},
            params={"limit": 1000},
        )
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, "Camera Backend 錯誤")
    cameras = resp.json().get("cameras", [])
    if allowed_ids is not None:
        allowed_set = set(allowed_ids)
        cameras = [c for c in cameras if c.get("id") in allowed_set]

    def annotate():
        # 平台與負責的二房東是「我的相機」；客戶授權與訪客授權是「分享給我」
        relations = relations_map(db, current_user)
        for c in cameras:
            relation, level = relations.get(c.get("id"), ("platform", "full"))
            c["is_shared"] = relation in ("customer", "guest")
            c["permission_level"] = level

        # 計費 v2：每台附 billing 欄位（鎖定／逾期）。非管理員看鎖定相機時清掉連線資訊與 NAS 路徑，
        # 避免拿 IP 反查 go2rtc 串流名稱或 serial 組 NAS 圖片網址（spec §8.2）。
        lock_map = get_lock_map(db)
        flags = camera_billing_flags(db, current_user)
        for c in cameras:
            c["billing"] = billing_field(db, current_user, c.get("id"), lock_map, flags)
            if c["billing"]["locked"] and current_user.role != "symotus_admin":
                for k in _LOCKED_STRIP_FIELDS:
                    c.pop(k, None)

    await run_in_threadpool(annotate)

    return {"cameras": cameras, "total": len(cameras)}


@router.post("")
async def create_camera(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """新增／配對相機：平台或二房東，且職務有「裝置」權限"""
    await run_in_threadpool(require_perm, db, current_user, "pair")
    cam_token = await platform_camera_token(db)
    body = await request.body()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras",
            headers={"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"},
            content=body,
        )
        try:
            resp_data = resp.json()
        except Exception:
            return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})

    if resp.status_code in (200, 201):
        camera_id = resp_data.get("id") or resp_data.get("basic_info", {}).get("id")
        if camera_id:
            await run_in_threadpool(_claim_ownership_for_pairing, db, current_user, camera_id)

    return JSONResponse(status_code=resp.status_code, content=resp_data)


def _claim_ownership_for_pairing(db: Session, user: User, camera_id) -> None:
    """二房東成員配對成功後，立即把相機歸給他的組織（2026-12-11）。

    平台成員配對的相機屬於平台直營，不用寫歸屬。已有人工指定的歸屬時不覆寫。
    相機已在 Camera Backend 建好，這裡失敗只記 log、不讓配對回錯（否則使用者重試會建出重複相機）；
    歸屬可由平台在相機總覽補上。
    """
    try:
        org = db.get(Organization, user.org_id) if user.org_id else None
        if org is None or org.tier != "reseller":
            return
        if set_ownership(db, int(camera_id), org.id, source="sync", by=user.id):
            default_on(db, user.id, int(camera_id))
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
    await run_in_threadpool(require_perm, db, current_user, "view", camera_id)
    cam_token = await platform_camera_token(db)
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, resp.text)
    data = resp.json()

    def annotate():
        # 目前帳號的權限等級：平台與負責的二房東是 full，其他人是拿到的授權等級
        data["my_permission"] = camera_relation(db, current_user, camera_id)[1]

        # 計費 v2：管理員進入鎖定相機時，前端靠這個欄位顯示「僅管理員可存取」橫幅
        data["billing"] = billing_field(db, current_user, camera_id)

    await run_in_threadpool(annotate)

    return data


@router.post("/{camera_id}/unbind")
async def unbind_camera(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    解除相機綁定，依「這台相機怎麼來的」分三種：
    - 平台、負責的二房東：真的向 Camera Backend 解除綁定；二房東的歸屬轉回平台直營。
    - 客戶組織：撤銷整個組織的授權，要「全功能管理」等級且職務能管理成員。
    - 訪客：只移除自己的存取。
    """

    def leave_or_check():
        relation, level = camera_relation(db, current_user, camera_id)
        if relation in ("customer", "guest"):
            require_perm(db, current_user, "view", camera_id)
            org = db.get(Organization, current_user.org_id) if current_user.org_id else None
            grant = active_grant(db, camera_id, org.id) if org is not None else None
            if grant is not None:
                if level != "full":
                    raise HTTPException(403, "需要完整(full)權限才能解除綁定")
                if "members" not in (member_actions(db, current_user, org) or frozenset()):
                    raise HTTPException(403, "這台相機授權給整個組織，請由組織管理員解除")
                revoke_grant(db, grant, "left_by_customer")
            guest = active_guest_grant(db, camera_id, current_user.id)
            if guest is not None:
                revoke_guest(db, guest, "left_by_guest")
            log_action(db, current_user, "camera_leave", "camera", camera_id, f"relation={relation}")
            db.commit()
            return relation

        require_perm(db, current_user, "device", camera_id)
        return relation

    relation = await run_in_threadpool(leave_or_check)
    if relation in ("customer", "guest"):
        return {"success": True, "message": "已移除相機存取權限"}

    cam_token = await platform_camera_token(db)
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}/unbind",
            headers={"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"},
            json={},
        )
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, resp.text)

    def finish():
        if relation == "owner_reseller":
            transfer_ownership(db, camera_id, None, by=current_user.id)
        # Camera Backend 只看到平台帳號，操作者以 auth 稽核為準
        log_action(db, current_user, "camera_unbind", "camera", camera_id, f"method=POST status={resp.status_code}")
        db.commit()

    await run_in_threadpool(finish)

    return resp.json()


@router.delete("/{camera_id:int}")  # 隱藏的永久刪除（前端只在 ?joseph 時顯示按鈕）
async def delete_camera(
    camera_id: int,
    confirm: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    永久刪除相機（破壞性，無法復原）。需 ?confirm=true 防誤觸。
    只有平台成員與負責的二房東、且職務有「裝置」權限的人能刪；被授權的客戶與訪客一律不行。
    平台 token 帶真實 camera_user_id：用 user_id=0 的 token 做寫入會被 Camera Backend 打 500。
    """
    if not confirm:
        raise HTTPException(400, "需帶 ?confirm=true 才會真正刪除")
    await run_in_threadpool(require_perm, db, current_user, "device", camera_id)
    cam_token = await platform_camera_token(db)

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.delete(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}",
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

    def finish():
        log_action(db, current_user, "camera.delete", "camera", camera_id, f"status={resp.status_code}")
        # 清掉 auth 這邊所有指向這台相機的資料（歸屬、組織授權、訪客授權、通知開關），避免死記錄
        purge_camera(db, camera_id)
        db.commit()

    await run_in_threadpool(finish)

    return {"success": True, "camera_id": camera_id}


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

    # 停拍／停上傳由計費決定（services/service_hold.py）。Camera Backend 只認平台 token，
    # 不擋的話有「設定」權限的人就能自己解除。先解一次百分號編碼，避免用編碼繞過。
    if "service-hold" in unquote(path).lower() and current_user.role != "symotus_admin":
        raise HTTPException(403, "停拍狀態只有平台管理員可以查看或變更")

    def check_and_audit():
        require_perm(db, current_user, action_for_proxy(request.method, path), camera_id)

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

    await run_in_threadpool(check_and_audit)

    cam_token = await platform_camera_token(db)
    body = await request.body()
    headers = {"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"}
    target_url = f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}" + (f"/{path}" if path else "")

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.request(
            method=request.method,
            url=target_url,
            headers=headers,
            content=body,
            params=dict(request.query_params),
        )
    if request.method not in ("GET", "HEAD"):
        # Camera Backend 只看到平台帳號，真正的操作者記在 auth 稽核

        def audit():
            log_action(db, current_user, "camera_write", "camera", camera_id,
                       f"path={path or '(rename)'} method={request.method} status={resp.status_code}")
            db.commit()

        await run_in_threadpool(audit)
    return JSONResponse(status_code=resp.status_code, content=resp.json() if resp.content else {})



# ── 送出前分析（precheck）輪詢代理 ──────────────────────────────────────────────
#
# 送出走通用 proxy（POST /cameras/{id}/timelapse-precheck，F-5 歸 timelapse.create），
# 但 Camera Backend 的輪詢端點是 GET /api/timelapse-prechecks/{precheck_id}，不在
# /cameras/{id}/ 底下，通用 proxy 接不到；瀏覽器又沒有 Camera Backend token，所以要
# 另開這條。precheck_id 是不可猜的 UUID，結果只有逐日張數統計，沒有 job id、影片或
# 照片連結，所以只要求登入，不再比對相機歸屬（送出時已經檢查過）。

precheck_router = APIRouter(tags=["cameras"])


@precheck_router.get("/timelapse-prechecks/{precheck_id}")
async def get_timelapse_precheck(
    precheck_id: str,
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", precheck_id):
        raise HTTPException(422, "precheck_id 格式不正確")
    url = f"{camera_backend.CAMERA_BACKEND_URL}/api/timelapse-prechecks/{precheck_id}"

    tok = await platform_camera_token(db)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {tok}"})
    except httpx.HTTPError as e:
        logger.warning("timelapse-precheck poll failed id=%s: %s", precheck_id, e)
        raise HTTPException(502, "連不到相機服務，請稍後再試")
    return JSONResponse(status_code=resp.status_code, content=resp.json() if resp.content else {})
