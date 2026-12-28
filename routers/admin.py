from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session
from database import get_db
from models import CameraNotifyPref, CameraOwnership, Organization, OrgJobRole, User, TechSupportGrant, CameraInvitation, InviteToken, AuditLog, RefreshToken
from schemas import UserResponse, TechSupportGrantResponse, AdminUserCreate
from auth import require_role, decode_token, hash_password
from audit import log_action
from config import settings
from datetime import datetime
from pydantic import BaseModel
from routers.invitations import _signup_limit
from permissions.catalog import TIER_LEGACY_ROLE
from permissions.engine import can
from permissions.writes import ensure_org
from services.notify_prefs import set_pref

router = APIRouter(prefix="/admin", tags=["admin"])

def _is_admin(x_service_key: str, authorization: str) -> bool:
    if bool(CAMERA_SERVICE_KEY) and x_service_key == CAMERA_SERVICE_KEY:
        return True
    if authorization:
        try:
            payload = decode_token(authorization.replace("Bearer ", ""))
            return payload.role == "symotus_admin"
        except Exception:
            pass
    return False


def _actor_user(authorization: str, db: Session):
    """從 Bearer JWT 解出操作者 User（稽核用）；service key 操作回 None。"""
    if authorization:
        try:
            payload = decode_token(authorization.replace("Bearer ", ""))
            return db.query(User).filter(User.id == payload.sub).first()
        except Exception:
            pass
    return None

@router.post("/users", response_model=UserResponse, status_code=201)
def create_user(
    body: AdminUserCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("symotus_admin")),
):
    """後台直接建帳（symotus_admin/reseller/end_user 皆可）。role 由 Pydantic
    Literal 限制在三個合法值，非法值 422；username/email 重複回 409。"""
    if db.query(User).filter(User.username == body.username).first():
        raise HTTPException(status_code=409, detail="username 已存在")
    email = (body.email or "").strip().casefold()
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(status_code=409, detail="email 已存在")
    # 從屬關係只有「end_user 掛在 reseller 底下」一層；其他角色帶 reseller_id 沒有任何邏輯會用到
    if body.reseller_id is not None and body.role != "end_user":
        raise HTTPException(status_code=422, detail="只有終端使用者可以指定所屬 Reseller")
    # email 統一存小寫，登入以大小寫不敏感比對
    user = User(
        username=body.username,
        email=email,
        full_name=body.full_name,
        hashed_password=hash_password(body.password),
        role=body.role,
        is_active=True,
        reseller_id=body.reseller_id,
        created_by=current_user.id,
    )
    db.add(user)
    db.flush()
    ensure_org(db, user)
    log_action(db, current_user, "user.create", "user", user.id, f"role={body.role}")
    db.commit()
    db.refresh(user)
    return user


MIN_PASSWORD_LENGTH = 8


class AdminResetPasswordRequest(BaseModel):
    new_password: str


@router.post("/users/{user_id}/password")
def admin_reset_password(
    user_id: int,
    body: AdminResetPasswordRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("symotus_admin")),
):
    """symotus_admin 替任一使用者重設密碼（免舊密碼）。
    重設後該使用者所有 refresh token 作廢，並寫 admin_reset_password 稽核。"""
    if len(body.new_password or "") < MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"新密碼至少需要 {MIN_PASSWORD_LENGTH} 個字元")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(404, "使用者不存在")
    user.hashed_password = hash_password(body.new_password)
    for token in db.query(RefreshToken).filter(RefreshToken.user_id == user.id,
                                               RefreshToken.revoked == False).all():
        token.revoked = True
    log_action(db, current_user, "admin_reset_password", "user", user.id, "hashed_password")
    db.commit()
    return {"ok": True, "user_id": user.id}


@router.get("/resellers")
def list_resellers(
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin"))
):
    resellers = db.query(User).filter(User.role == "reseller").all()
    result = []
    for u in resellers:
        # 相機數＝所屬組織負責的相機
        cam_count = db.query(CameraOwnership).filter(
            CameraOwnership.reseller_org_id == u.org_id).count() if u.org_id else 0
        result.append({
            "id": u.id,
            "username": u.username,
            "full_name": u.full_name,
            "email": u.email,
            "role": u.role,
            "is_active": u.is_active,
            "camera_count": cam_count,
        })
    return result

@router.get("/resellers/{reseller_id}/users", response_model=list[UserResponse])
def reseller_users(
    reseller_id: int,
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin"))
):
    return db.query(User).filter(User.reseller_id == reseller_id).all()

@router.get("/support/grants", response_model=list[TechSupportGrantResponse])
def all_grants(
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin"))
):
    return db.query(TechSupportGrant).filter(
        TechSupportGrant.expires_at > datetime.utcnow(),
        TechSupportGrant.revoked_at == None
    ).all()


import os
CAMERA_SERVICE_KEY = os.environ.get("CAMERA_SERVICE_KEY", "")

@router.get("/notify-prefs")
def list_notify_prefs(db: Session = Depends(get_db), _=Depends(require_role("symotus_admin"))):
    """所有帳號的開機通知開關（帳號詳情用）。沒有列＝沒開。"""
    return [{"user_id": p.user_id, "camera_id": p.camera_id, "enabled": bool(p.enabled)}
            for p in db.query(CameraNotifyPref).order_by(CameraNotifyPref.user_id, CameraNotifyPref.camera_id)]


class NotifyPrefBody(BaseModel):
    user_id: int
    camera_id: int
    enabled: bool


@router.put("/notify-prefs")
def put_notify_pref(body: NotifyPrefBody, db: Session = Depends(get_db),
                    current_user: User = Depends(require_role("symotus_admin"))):
    """替別人開關某台相機的開機通知。只能替看得到這台相機的人開。"""
    target = db.get(User, body.user_id)
    if target is None:
        raise HTTPException(404, "帳號不存在")
    if body.enabled and not can(db, target, "view", body.camera_id).allowed:
        raise HTTPException(400, "這個帳號看不到這台相機，不能開通知")
    set_pref(db, target.id, body.camera_id, body.enabled)
    log_action(db, current_user, "notify_pref", "user", target.id,
               f"camera={body.camera_id} enabled={body.enabled}")
    db.commit()
    return body.model_dump()


@router.get("/users")
def list_all_users(
    x_service_key: str = Header(None),
    authorization: str = Header(None),
    db: Session = Depends(get_db),
):
    """列出所有用戶（service key 或 symotus_admin JWT 保護）"""
    if not _is_admin(x_service_key, authorization):
        raise HTTPException(status_code=403, detail="Invalid service key")
    users = db.query(User).all()
    orgs = {o.id: o for o in db.query(Organization).all()}
    roles = {r.id: r.name for r in db.query(OrgJobRole).all()}

    def _org(u, attr):
        o = orgs.get(u.org_id) if u.org_id else None
        return getattr(o, attr) if o else None
    return [{"id": u.id, "username": u.username, "email": u.email,
             "role": u.role,
             "is_active": u.is_active,
             "engineering_mode": bool(u.engineering_mode),
             "jobs_view_all": bool(u.jobs_view_all),
             "full_name": u.full_name, "reseller_id": u.reseller_id,
             "has_password": bool(u.hashed_password),
             "created_at": u.created_at.isoformat() if u.created_at else None,
             # 子專案 4B-1：帳號清單第二行「組織 · 職務」
             "org_id": u.org_id, "org_name": _org(u, "name"), "org_tier": _org(u, "tier"),
             "job_role_id": u.job_role_id,
             "job_role_name": roles.get(u.job_role_id) if u.job_role_id else None} for u in users]


@router.put("/users/{user_id}")
def update_user_admin(
    user_id: int,
    body: dict,
    x_service_key: str = Header(None),
    authorization: str = Header(None),
    db: Session = Depends(get_db),
):
    """更新用戶屬性：role、is_active、reseller_id、engineering_mode、jobs_view_all
    （service key 或 symotus_admin JWT 保護）。
    camera_email/camera_user_id 已移除可寫欄位（Task 5：非 admin 不再綁 Camera Backend）。
    engineering_mode 只影響前端畫面（顯示工程測試用設定），不是權限。
    jobs_view_all 是權限：/jobs 讀路徑放寬到全部任務（寫路徑不放寬）。"""
    if not _is_admin(x_service_key, authorization):
        raise HTTPException(status_code=403, detail="Invalid service key")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    changes = {k: body[k] for k in ("role", "is_active", "reseller_id", "engineering_mode", "jobs_view_all") if k in body}
    if "role" in body and body["role"] not in ("symotus_admin", "reseller", "end_user"):
        raise HTTPException(status_code=400, detail="role 僅能是 symotus_admin/reseller/end_user")
    # 從屬關係只有「end_user 掛在 reseller 底下」一層：以更新後的角色判斷
    final_role = body.get("role", user.role)
    if body.get("reseller_id") is not None and final_role != "end_user":
        raise HTTPException(status_code=400, detail="只有終端使用者可以指定所屬 Reseller")
    if "role" in body and user.org_id is not None:
        org = db.get(Organization, user.org_id)
        if org is not None and TIER_LEGACY_ROLE[org.tier] != body["role"]:
            raise HTTPException(status_code=400, detail="這個帳號已有所屬組織，要改身分請用「移到其他組織」")
    if "role" in body:
        user.role = body["role"]
        if final_role != "end_user" and user.reseller_id is not None:
            user.reseller_id = None  # 改成非終端角色時一併解除從屬
            changes["reseller_id"] = None
    if "is_active" in body:
        user.is_active = body["is_active"]
    if "reseller_id" in body:
        user.reseller_id = body["reseller_id"]  # 可為 null（解除從屬）
    if "engineering_mode" in body:
        if not isinstance(body["engineering_mode"], bool):
            raise HTTPException(status_code=400, detail="engineering_mode 必須是布林值")
        user.engineering_mode = body["engineering_mode"]
    if "jobs_view_all" in body:
        if not isinstance(body["jobs_view_all"], bool):
            raise HTTPException(status_code=400, detail="jobs_view_all 必須是布林值")
        user.jobs_view_all = body["jobs_view_all"]
    db.flush()
    ensure_org(db, user)
    log_action(db, _actor_user(authorization, db), "update_user", "user", user.id,
               f"{user.username} -> {changes}")
    db.commit()
    return {"id": user.id, "username": user.username, "email": user.email,
            "role": user.role, "is_active": user.is_active,
            "reseller_id": user.reseller_id,
            "engineering_mode": bool(user.engineering_mode),
            "jobs_view_all": bool(user.jobs_view_all)}


@router.get("/audit-logs")
def list_audit_logs(
    limit: int = 100,
    offset: int = 0,
    action: str = None,
    actor: str = None,
    target_type: str = None,
    since: str = None,
    until: str = None,
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin")),
):
    """管理操作稽核記錄（新→舊）。篩選：action / actor（username 前綴）/ target_type /
    since / until（YYYY-MM-DD）；offset+limit 分頁；回傳含 total 供「載入更多」判斷。"""
    q = db.query(AuditLog)
    if action:
        q = q.filter(AuditLog.action == action)
    if actor:
        q = q.filter(AuditLog.actor_username.ilike(f"{actor}%"))
    if target_type:
        q = q.filter(AuditLog.target_type == target_type)
    try:
        if since:
            q = q.filter(AuditLog.created_at >= datetime.fromisoformat(since))
        if until:
            # until 含當日：加一天做開區間
            from datetime import timedelta
            q = q.filter(AuditLog.created_at < datetime.fromisoformat(until) + timedelta(days=1))
    except ValueError:
        raise HTTPException(400, "since/until 需為 YYYY-MM-DD")
    total = q.count()
    rows = q.order_by(AuditLog.id.desc()).offset(max(offset, 0)).limit(min(max(limit, 1), 500)).all()
    return {
        "total": total,
        "offset": max(offset, 0),
        "items": [{
            "id": r.id, "actor_id": r.actor_id, "actor_username": r.actor_username,
            "action": r.action, "target_type": r.target_type, "target_id": r.target_id,
            "detail": r.detail,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        } for r in rows],
    }


@router.get("/support-grants")
def list_support_grants(
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin")),
):
    """技術支援授權完整列表（含已過期/已撤銷，附 reseller 名稱與有效狀態）。
    注意：此機制目前僅為記錄，不影響存取判斷（admin 本就全通行）。"""
    now = datetime.utcnow()
    usernames = {u.id: (u.full_name or u.username) for u in db.query(User).all()}
    grants = db.query(TechSupportGrant).order_by(TechSupportGrant.id.desc()).all()
    result = []
    for g in grants:
        if g.revoked_at:
            status = "revoked"
        elif g.expires_at and g.expires_at < now:
            status = "expired"
        else:
            status = "active"
        result.append({
            "id": g.id, "reseller_id": g.reseller_id,
            "reseller_name": usernames.get(g.reseller_id),
            "camera_ids": g.camera_ids, "status": status,
            "expires_at": g.expires_at.isoformat() if g.expires_at else None,
            "revoked_at": g.revoked_at.isoformat() if g.revoked_at else None,
            "created_at": g.created_at.isoformat() if g.created_at else None,
        })
    return result


@router.get("/invitations")
def list_all_invitations(
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin")),
):
    """全部邀請合併檢視：相機分享邀請（camera_invitations）＋帳號註冊邀請（invite_tokens）。
    effective_status 對 pending 且已過期者標記 expired（資料庫 status 不動）。"""
    now = datetime.utcnow()
    usernames = {u.id: (u.full_name or u.username) for u in db.query(User).all()}

    def eff(status, expires_at):
        if status == "pending" and expires_at and expires_at < now:
            return "expired"
        return status

    cam_invs = db.query(CameraInvitation).order_by(CameraInvitation.created_at.desc()).all()
    tokens = db.query(InviteToken).order_by(InviteToken.created_at.desc()).all()
    return {
        "camera_invitations": [{
            "id": i.id, "token": i.token, "camera_id": i.camera_id, "camera_name": i.camera_name,
            "inviter_id": i.inviter_id, "inviter_name": usernames.get(i.inviter_id),
            "invitee_id": i.invitee_id, "invitee_name": usernames.get(i.invitee_id),
            "permission_level": i.permission_level, "is_public": i.is_public,
            "status": i.status, "effective_status": eff(i.status, i.expires_at),
            "invite_url": f"{settings.FRONTEND_URL}/camera-invite/{i.token}",
            "expires_at": i.expires_at.isoformat() if i.expires_at else None,
            "created_at": i.created_at.isoformat() if i.created_at else None,
            "signup_count": i.signup_count or 0,
            "signup_limit": _signup_limit(i),
        } for i in cam_invs],
        "invite_tokens": [{
            "id": t.id, "token": t.token,
            "inviter_id": t.reseller_id, "inviter_name": usernames.get(t.reseller_id),
            "email": t.email, "intended_role": t.intended_role, "camera_ids": t.camera_ids,
            "status": t.status, "effective_status": eff(t.status, t.expires_at),
            "accepted_by": t.accepted_by, "accepted_by_name": usernames.get(t.accepted_by),
            "invite_url": f"{settings.FRONTEND_URL}/invite/{t.token}",
            "expires_at": t.expires_at.isoformat() if t.expires_at else None,
            "created_at": t.created_at.isoformat() if t.created_at else None,
        } for t in tokens],
    }


@router.post("/invitations/cleanup")
def cleanup_expired_invitations(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("symotus_admin")),
):
    """把 pending 但已過期的邀請（兩種）狀態寫回 expired（效果同 effective_status，寫實 DB）"""
    now = datetime.utcnow()
    n_tokens = db.query(InviteToken).filter(
        InviteToken.status == "pending",
        InviteToken.expires_at < now,
    ).update({"status": "expired"})
    n_invs = db.query(CameraInvitation).filter(
        CameraInvitation.status == "pending",
        CameraInvitation.expires_at != None,  # noqa: E711
        CameraInvitation.expires_at < now,
    ).update({"status": "expired"})
    log_action(db, current_user, "cleanup_invitations", "invitation", None,
               f"invite_tokens={n_tokens} camera_invitations={n_invs}")
    db.commit()
    return {"invite_tokens_expired": n_tokens, "camera_invitations_expired": n_invs}
