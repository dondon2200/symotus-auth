"""
相機存取權限請求（2026-11-23）

新增相機時，掃到或輸入的相機若系統裡已經有：
- 自己有權限 → 前端直接進相機設定頁（POST /access-requests/lookup 回 has_access=True）。
- 自己沒權限 → 送出權限請求（POST /access-requests），由該相機的全功能管理者
  或 symotus_admin 在分享管理頁核准（選權限等級）或拒絕；兩邊都會收到 LINE 通知。

為什麼不放在 /cameras 底下：/cameras/{camera_id}/{path} 是通用代理 catch-all，
而且這裡的端點都不以路徑帶 camera_id（相機還不屬於請求者，鎖機閘門不適用於「查詢」）。
"""
import logging
from datetime import datetime
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from audit import log_action
from auth import get_current_user
from database import get_db
from models import CameraAccessRequest, CameraOwnership, Organization, User
from services import camera_backend
from routers.auth import _rate_limit
from schemas import utc_iso
from services.access_request_notifier import notify_decision, notify_new_request
from services.billing_v2 import assert_camera_unlocked
from permissions.engine import camera_relation, check_user_and_org, member_actions
from permissions.gate import require_perm
from permissions.writes import InvariantError, ensure_org, grant_to_user

router = APIRouter(prefix="/access-requests", tags=["access-requests"])
logger = logging.getLogger(__name__)

PERMISSION_LEVELS = ("full", "photos_stream", "stream_only")


def _display_name(u: Optional[User]) -> str:
    if not u:
        return "未知"
    return u.full_name or u.username or u.email or f"使用者 #{u.id}"


async def _all_cameras() -> list[dict]:
    """用 admin token 取 Camera Backend 的完整相機清單。

    查「這台相機系統裡有沒有」不能用請求者自己的 token —— 他看不到別人的相機，
    這正是要查的情況。取不到清單時拋 502，不要回「不存在」：那會讓前端接著建立重複的相機。"""
    tok = await camera_backend._get_admin_camera_token()
    if not tok:
        raise HTTPException(502, detail={"code": "CAMERA_BACKEND_UNAVAILABLE", "message": "暫時查不到相機資料，請稍後再試"})
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras",
                headers={"Authorization": f"Bearer {tok}"},
                params={"limit": 1000},
            )
    except Exception as e:
        logger.warning("access_requests: 取相機清單失敗: %s", e)
        raise HTTPException(502, detail={"code": "CAMERA_BACKEND_UNAVAILABLE", "message": "暫時查不到相機資料，請稍後再試"})
    if resp.status_code != 200:
        logger.warning("access_requests: 取相機清單回 %s", resp.status_code)
        raise HTTPException(502, detail={"code": "CAMERA_BACKEND_UNAVAILABLE", "message": "暫時查不到相機資料，請稍後再試"})
    return resp.json().get("cameras", []) or []


def find_camera(cameras: list[dict], ip_address: Optional[str], port: Optional[int],
                serial: Optional[str]) -> Optional[dict]:
    """先比序號（機身唯一），比不到再比 IP＋埠號。"""
    serial = (serial or "").strip()
    if serial:
        for c in cameras:
            if str(c.get("device_serial_id") or "").strip() == serial:
                return c
    ip = (ip_address or "").strip()
    if ip:
        for c in cameras:
            if c.get("ip_address") == ip and (port is None or c.get("port") == port):
                return c
    return None


def _match_info(cam: dict, serial: Optional[str]) -> dict:
    """比到的依據，以及這是不是換機。

    新機接上原路由器後 IP 不變，會以 IP 對到舊相機；序號不同就是換機。
    相機還沒讀到序號時無從比較，當作同一台；已撤下裝置（released）的則一定是要接新機。"""
    asked = (serial or "").strip()
    current = str(cam.get("device_serial_id") or "").strip()
    by_serial = bool(asked) and asked == current
    replacement = bool(asked) and not by_serial and (bool(current) or cam.get("binding_status") == "released")
    return {
        "matched_by": "serial" if by_serial else "ip",
        "replacement_candidate": replacement,
        "current_serial": current or None,
        "ip_address": cam.get("ip_address"),
    }


def _has_access(db: Session, user: User, camera_id: int) -> bool:
    allowed = camera_backend.get_allowed_camera_ids(user, db)
    return allowed is None or camera_id in allowed


def _pending(db: Session, user_id: int, camera_id: int) -> Optional[CameraAccessRequest]:
    return db.query(CameraAccessRequest).filter(
        CameraAccessRequest.requester_id == user_id,
        CameraAccessRequest.camera_id == camera_id,
        CameraAccessRequest.status == "pending",
    ).order_by(CameraAccessRequest.id.desc()).first()


def _can_decide(db: Session, user: User, camera_id: int) -> bool:
    """能處理這台相機請求的人：平台或負責的二房東，且職務有「授權」權限。"""
    relation, _level = camera_relation(db, user, camera_id)
    if relation not in ("platform", "owner_reseller"):
        return False
    org = db.get(Organization, user.org_id)
    return "grant" in (member_actions(db, user, org) or frozenset())


def approver_ids(db: Session, camera_id: int) -> list[int]:
    """這台相機的請求要通知誰。"""
    own = db.get(CameraOwnership, camera_id)
    orgs = [o.id for o in db.query(Organization).filter(Organization.tier == "admin").all()]
    if own is not None and own.reseller_org_id:
        orgs.append(own.reseller_org_id)
    return sorted(u.id for u in db.query(User).filter(User.org_id.in_(orgs), User.is_active.is_(True)).all()
                  if _can_decide(db, u, camera_id))


# ── 查詢：這台相機存在嗎、我有沒有權限 ────────────────────────────────────────
class LookupBody(BaseModel):
    ip_address: Optional[str] = Field(default=None, max_length=64)
    port: Optional[int] = None
    serial: Optional[str] = Field(default=None, max_length=64)


@router.post("/lookup")
async def lookup_camera(
    body: LookupBody,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """新增相機前先查。沒權限的人只拿得到 camera_id 與自己的請求狀態，拿不到相機名稱
    —— IP 很好猜，不能讓人靠掃 IP 列出別人的工地名稱。"""
    _rate_limit(request, "camera_lookup", 30)
    if not (body.ip_address or "").strip() and not (body.serial or "").strip():
        raise HTTPException(400, "請提供相機的 IP 位址或序號")
    cam = find_camera(await _all_cameras(), body.ip_address, body.port, body.serial)
    if not cam or cam.get("id") is None:
        return {"exists": False}
    camera_id = int(cam["id"])
    if await run_in_threadpool(_has_access, db, current_user, camera_id):
        resp = {"exists": True, "camera_id": camera_id, "has_access": True, "camera_name": cam.get("name")}
        # 只有平台管理員能換機；計費鎖定相機的 IP 與序號不可經由此端點外流（GET /cameras 同樣剝除）
        if current_user.role == "symotus_admin":
            resp.update(_match_info(cam, body.serial))
        return resp
    pending = await run_in_threadpool(_pending, db, current_user.id, camera_id)
    return {"exists": True, "camera_id": camera_id, "has_access": False, "request_pending": pending is not None}


# ── 送出請求 ──────────────────────────────────────────────────────────────────
class CreateRequestBody(BaseModel):
    camera_id: int
    note: Optional[str] = Field(default=None, max_length=200)


@router.post("")
async def create_access_request(
    body: CreateRequestBody,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _rate_limit(request, "access_request_create", 10)

    def reuse_existing():
        if _has_access(db, current_user, body.camera_id):
            raise HTTPException(400, detail={"code": "ALREADY_HAS_ACCESS", "message": "您已經有這台相機的權限"})

        existing = _pending(db, current_user.id, body.camera_id)
        if existing:
            return {"id": existing.id, "status": "pending", "reused": True}
        return None

    reused = await run_in_threadpool(reuse_existing)
    if reused:
        return reused

    cam = next((c for c in await _all_cameras() if c.get("id") == body.camera_id), None)
    if not cam:
        raise HTTPException(404, "相機不存在")

    def create():
        # 計費 v2：鎖定中的相機不開放新的存取（與接受分享連結同一條規則）
        assert_camera_unlocked(db, current_user, body.camera_id)

        # 鎖住申請人自己的列再查一次：連點兩下會同時通過前面的檢查
        db.query(User.id).filter(User.id == current_user.id).with_for_update().first()
        existing = _pending(db, current_user.id, body.camera_id)
        if existing:
            return {"id": existing.id, "status": "pending", "reused": True}

        req = CameraAccessRequest(
            camera_id=body.camera_id,
            camera_name=cam.get("name") or f"相機 #{body.camera_id}",
            requester_id=current_user.id,
            note=(body.note or "").strip() or None,
            status="pending",
        )
        db.add(req)
        db.flush()
        log_action(db, current_user, "camera_access_request", "camera_access_request", req.id,
                   f"camera_id={body.camera_id}")
        db.commit()

        notify_new_request(db, approver_ids(db, body.camera_id), _display_name(current_user), req.camera_name)
        return {"id": req.id, "status": "pending"}

    return await run_in_threadpool(create)


# ── 待我處理的請求 ────────────────────────────────────────────────────────────
@router.get("/incoming")
def list_incoming(
    status: str = "pending",
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """平台看全部；二房東只看自己負責的相機；其他人沒有可處理的請求。
    status=all 連已處理的一起回（最近 100 筆）。"""
    org, problem = check_user_and_org(db, current_user)
    if problem or org is None or org.tier == "end_user" \
            or "grant" not in (member_actions(db, current_user, org) or frozenset()):
        return []
    q = db.query(CameraAccessRequest)
    if status != "all":
        q = q.filter(CameraAccessRequest.status == status)
    if org.tier != "admin":
        mine = [o.camera_id for o in db.query(CameraOwnership).filter(
            CameraOwnership.reseller_org_id == org.id).all()]
        if not mine:
            return []
        q = q.filter(CameraAccessRequest.camera_id.in_(mine))
    rows = q.order_by(CameraAccessRequest.created_at.desc()).limit(100).all()
    users = {u.id: u for u in db.query(User).filter(
        User.id.in_({r.requester_id for r in rows} | {r.decided_by for r in rows if r.decided_by})
    ).all()} if rows else {}
    return [{
        "id": r.id,
        "camera_id": r.camera_id,
        "camera_name": r.camera_name or f"相機 #{r.camera_id}",
        "requester_name": _display_name(users.get(r.requester_id)),
        "requester_email": getattr(users.get(r.requester_id), "email", None),
        "note": r.note,
        "status": r.status,
        "permission_level": r.permission_level,
        "decided_by_name": _display_name(users.get(r.decided_by)) if r.decided_by else None,
        "created_at": utc_iso(r.created_at),
        "decided_at": utc_iso(r.decided_at),
    } for r in rows]


# ── 核准／拒絕 ────────────────────────────────────────────────────────────────
class ApproveBody(BaseModel):
    permission_level: str = "photos_stream"


def _load_for_decision(db: Session, req_id: int, current_user: User) -> CameraAccessRequest:
    # 鎖到 commit：同時按兩次核准／拒絕，第二個會等到結果再回 409，不會重複授權或通知
    req = db.query(CameraAccessRequest).filter(CameraAccessRequest.id == req_id).with_for_update().first()
    # 無權處理的人不該知道這筆請求存在 → 一律 404
    if not req or not _can_decide(db, current_user, req.camera_id):
        raise HTTPException(404, "請求不存在")
    if req.status != "pending":
        raise HTTPException(409, detail={"code": "REQUEST_ALREADY_DECIDED", "message": "這筆請求已經處理過了"})
    return req


@router.post("/{req_id}/approve")
def approve_access_request(
    req_id: int,
    body: ApproveBody,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if body.permission_level not in PERMISSION_LEVELS:
        raise HTTPException(400, "未知的權限模式")
    req = _load_for_decision(db, req_id, current_user)
    # 一併鎖住申請人：他的另一筆申請可能正由別人核准，兩邊會搶著決定他的上層與組織
    requester = db.query(User).filter(User.id == req.requester_id).with_for_update().first()
    if not requester or not requester.is_active:
        raise HTTPException(400, "請求者的帳號已停用或不存在")

    # 沒有上層的 end_user：核准的人成為他的上層，並替他建立客戶組織（與接受分享連結同一條規則）
    if requester.role == "end_user" and requester.org_id is None and not requester.reseller_id:
        requester.reseller_id = current_user.id
    ensure_org(db, requester)
    require_perm(db, current_user, "grant", req.camera_id, target_org_id=requester.org_id)
    try:
        level = grant_to_user(db, req.camera_id, requester, body.permission_level, by=current_user)
    except InvariantError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    req.status = "approved"
    req.permission_level = level
    req.decided_by = current_user.id
    req.decided_at = datetime.utcnow()
    log_action(db, current_user, "approve_camera_access_request", "camera_access_request", req.id,
               f"camera_id={req.camera_id} requester={requester.id} level={level}")
    db.commit()

    notify_decision(db, requester.id, req.camera_name or f"相機 #{req.camera_id}", True, req.camera_id)
    return {"id": req.id, "status": "approved", "permission_level": level}


@router.post("/{req_id}/reject")
def reject_access_request(
    req_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = _load_for_decision(db, req_id, current_user)
    req.status = "rejected"
    req.decided_by = current_user.id
    req.decided_at = datetime.utcnow()
    log_action(db, current_user, "reject_camera_access_request", "camera_access_request", req.id,
               f"camera_id={req.camera_id} requester={req.requester_id}")
    db.commit()

    notify_decision(db, req.requester_id, req.camera_name or f"相機 #{req.camera_id}", False, req.camera_id)
    return {"id": req.id, "status": "rejected"}
