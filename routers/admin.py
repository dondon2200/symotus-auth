from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session
from database import get_db
from models import Organization, OrgJobRole, User, CameraAccess, TechSupportGrant, CameraInvitation, InviteToken, AuditLog, RefreshToken
from schemas import UserResponse, TechSupportGrantResponse, AdminUserCreate
from auth import require_role, decode_token, hash_password
from audit import log_action
from config import settings
from datetime import datetime
from pydantic import BaseModel
from routers.invitations import _signup_limit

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
        # 相機數 = camera_access（自己配對或被授權）
        cam_count = db.query(CameraAccess).filter(CameraAccess.user_id == u.id).count()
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

@router.get("/camera-access-by-user/{user_id}")
def camera_access_by_user(
    user_id: int,
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin")),
):
    """列出某用戶所有 camera_access 的相機（F-6：改用 symotus_admin JWT，移除前端明碼 service-key）
    保留 id/name/ip_address/online_status 舊欄位（舊 /admin/users 頁相容），另附授權明細。"""
    accesses = db.query(CameraAccess).filter(CameraAccess.user_id == user_id).all()
    granter_ids = {a.granted_by for a in accesses if a.granted_by}
    granters = {u.id: u.username for u in db.query(User).filter(User.id.in_(granter_ids)).all()} if granter_ids else {}
    return [{
        "id": a.camera_id, "name": None, "ip_address": None, "online_status": False,
        "access_id": a.id,
        "camera_id": a.camera_id,
        "permission_level": a.permission_level or "photos_stream",
        "granted_by": a.granted_by,
        "granter_username": granters.get(a.granted_by),
        "notify_on_online": a.notify_on_online,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    } for a in accesses]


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

@router.delete("/camera-access")
def remove_camera_access(
    camera_id: int,
    user_id: int,
    x_service_key: str = Header(None),
    authorization: str = Header(None),
    db: Session = Depends(get_db),
):
    """刪除特定用戶對特定相機的存取權（service key 或 symotus_admin JWT 保護）"""
    if not _is_admin(x_service_key, authorization):
        raise HTTPException(status_code=403, detail="Invalid service key")
    deleted = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id,
        CameraAccess.user_id == user_id,
    ).delete()
    log_action(db, _actor_user(authorization, db), "revoke_access", "camera_access", None,
               f"camera={camera_id} user={user_id}")
    db.commit()
    return {"deleted": deleted, "camera_id": camera_id, "user_id": user_id}


@router.patch("/camera-access/{access_id}")
def update_camera_access(
    access_id: int,
    body: dict,
    x_service_key: str = Header(None),
    authorization: str = Header(None),
    db: Session = Depends(get_db),
):
    """更新單筆授權：permission_level / notify_on_online（service key 或 symotus_admin JWT 保護）"""
    if not _is_admin(x_service_key, authorization):
        raise HTTPException(status_code=403, detail="Invalid service key")
    access = db.query(CameraAccess).filter(CameraAccess.id == access_id).first()
    if not access:
        raise HTTPException(status_code=404, detail="camera_access not found")
    if "permission_level" in body:
        if body["permission_level"] not in ("full", "photos_stream", "stream_only"):
            raise HTTPException(status_code=400, detail="permission_level 僅能是 full/photos_stream/stream_only")
        access.permission_level = body["permission_level"]
    if "notify_on_online" in body:
        access.notify_on_online = bool(body["notify_on_online"])
    log_action(db, _actor_user(authorization, db), "update_access", "camera_access", access.id,
               f"camera={access.camera_id} user={access.user_id} -> {body}")
    db.commit()
    db.refresh(access)
    return {"id": access.id, "camera_id": access.camera_id, "user_id": access.user_id,
            "permission_level": access.permission_level, "notify_on_online": access.notify_on_online}

@router.get("/camera-access/{camera_id}")
def get_camera_access(
    camera_id: int,
    x_service_key: str = Header(None),
    db: Session = Depends(get_db),
):
    """列出特定相機的所有存取用戶"""
    if x_service_key != CAMERA_SERVICE_KEY:
        raise HTTPException(status_code=403, detail="Invalid service key")
    rows = db.query(CameraAccess).filter(CameraAccess.camera_id == camera_id).all()
    users = []
    for r in rows:
        u = db.query(User).filter(User.id == r.user_id).first()
        users.append({"access_id": r.id, "user_id": r.user_id,
                      "email": u.email if u else None,
                      "username": u.username if u else None})
    return {"camera_id": camera_id, "users": users}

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


@router.get("/camera-access-all")
def list_all_camera_access(
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin")),
):
    """全部 camera_access 授權列（帳號總覽的授權數與授權矩陣共用資料源）"""
    rows = db.query(CameraAccess).all()
    usernames = {u.id: u.username for u in db.query(User).all()}
    return [{
        "access_id": a.id, "camera_id": a.camera_id,
        "user_id": a.user_id, "username": usernames.get(a.user_id),
        "granted_by": a.granted_by, "granter_username": usernames.get(a.granted_by),
        "permission_level": a.permission_level or "photos_stream",
        "notify_on_online": a.notify_on_online,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    } for a in rows]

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
    log_action(db, _actor_user(authorization, db), "update_user", "user", user.id,
               f"{user.username} -> {changes}")
    db.commit()
    return {"id": user.id, "username": user.username, "email": user.email,
            "role": user.role, "is_active": user.is_active,
            "reseller_id": user.reseller_id,
            "engineering_mode": bool(user.engineering_mode),
            "jobs_view_all": bool(user.jobs_view_all)}


@router.post("/camera-access")
def add_camera_access(
    body: dict,
    x_service_key: str = Header(None),
    authorization: str = Header(None),
    db: Session = Depends(get_db),
):
    """手動新增 camera_access 記錄（admin 用）"""
    if not _is_admin(x_service_key, authorization):
        raise HTTPException(status_code=403, detail="Invalid service key")
    camera_id = body.get("camera_id")
    user_id = body.get("user_id")
    granted_by = body.get("granted_by", user_id)
    permission_level = body.get("permission_level", "full")
    if not camera_id or not user_id:
        raise HTTPException(status_code=400, detail="camera_id and user_id required")
    existing = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id,
        CameraAccess.user_id == user_id,
    ).first()
    if existing:
        return {"status": "already_exists", "id": existing.id}
    access = CameraAccess(
        camera_id=camera_id,
        user_id=user_id,
        granted_by=granted_by,
        permission_level=permission_level,
        invitation_id=0,  # 非邀請來源（哨兵，避免撤銷連結時 NULL fallback 誤刪）
    )
    db.add(access)
    log_action(db, _actor_user(authorization, db), "grant_access", "camera_access", None,
               f"camera={camera_id} user={user_id} level={permission_level}")
    db.commit()
    db.refresh(access)
    return {"status": "created", "id": access.id, "camera_id": camera_id, "user_id": user_id}

@router.get("/policies")
def list_feature_policies(
    db: Session = Depends(get_db),
    _=Depends(require_role("symotus_admin")),
):
    """功能權限政策列表（順序依目錄定義）"""
    from models import FeaturePolicy
    from policies import FEATURE_DEFAULTS
    defaults = {k: lv for k, lv, _ in FEATURE_DEFAULTS}
    rows = {p.feature_key: p for p in db.query(FeaturePolicy).all()}
    order = [k for k, _, _ in FEATURE_DEFAULTS]
    result = []
    for key in order + [k for k in rows if k not in order]:
        p = rows.get(key)
        if not p:
            continue
        result.append({
            "feature_key": p.feature_key, "min_level": p.min_level,
            "enabled": p.enabled, "description": p.description,
            "default_level": defaults.get(p.feature_key),
            "is_default": p.enabled and p.min_level == defaults.get(p.feature_key),
            "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        })
    return result


@router.put("/policies/{feature_key}")
def update_feature_policy(
    feature_key: str,
    body: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("symotus_admin")),
):
    """更新單一功能政策：min_level / enabled（寫稽核；cache 60 秒內生效）"""
    from models import FeaturePolicy
    from policies import LEVEL_ORDER, invalidate_cache
    p = db.query(FeaturePolicy).filter(FeaturePolicy.feature_key == feature_key).first()
    if not p:
        raise HTTPException(404, "policy not found")
    changes = {}
    if "min_level" in body:
        if body["min_level"] not in LEVEL_ORDER:
            raise HTTPException(400, f"min_level 僅能是 {'/'.join(LEVEL_ORDER)}")
        changes["min_level"] = body["min_level"]
        p.min_level = body["min_level"]
    if "enabled" in body:
        changes["enabled"] = bool(body["enabled"])
        p.enabled = bool(body["enabled"])
    if not changes:
        raise HTTPException(400, "沒有可更新的欄位（min_level / enabled）")
    p.updated_by = current_user.id
    log_action(db, current_user, "update_policy", "feature_policy", p.id,
               f"{feature_key} -> {changes}")
    db.commit()
    invalidate_cache()
    return {"feature_key": p.feature_key, "min_level": p.min_level, "enabled": p.enabled}


@router.post("/policies/reset")
def reset_feature_policies(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role("symotus_admin")),
):
    """一鍵還原全部政策為種子預設（防止改壞把功能鎖死）"""
    from models import FeaturePolicy
    from policies import FEATURE_DEFAULTS, invalidate_cache
    for key, level, desc in FEATURE_DEFAULTS:
        p = db.query(FeaturePolicy).filter(FeaturePolicy.feature_key == key).first()
        if p:
            p.min_level = level; p.enabled = True; p.updated_by = current_user.id
        else:
            db.add(FeaturePolicy(feature_key=key, min_level=level, description=desc, enabled=True))
    log_action(db, current_user, "reset_policies", "feature_policy", None, "restore all defaults")
    db.commit()
    invalidate_cache()
    return {"ok": True}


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


@router.post("/migrate/add-camera-user-id")
def migrate_add_camera_user_id(
    x_service_key: str = Header(None),
    db: Session = Depends(get_db),
):
    """一次性 migration：加 camera_user_id 欄位並設定 admin@timelapse.com"""
    if x_service_key != CAMERA_SERVICE_KEY:
        raise HTTPException(status_code=403, detail="Invalid service key")
    from sqlalchemy import text
    try:
        db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS camera_user_id INTEGER"))
        db.execute(text("UPDATE users SET camera_user_id = 1 WHERE email = 'admin@timelapse.com'"))
        db.commit()
        # 查結果
        result = db.execute(text("SELECT id, email, camera_user_id FROM users")).fetchall()
        return {"ok": True, "users": [{"id": r[0], "email": r[1], "camera_user_id": r[2]} for r in result]}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/migrate/fix-camera-invitations")
def fix_camera_invitations(db: Session = Depends(get_db), service_key: str = Header(None, alias="x-service-key")):
    """一次性：補上 camera_invitations 和 camera_access 缺少的欄位"""
    if service_key != CAMERA_SERVICE_KEY:
        raise HTTPException(403, "Forbidden")
    from sqlalchemy import text
    results = []
    sqls = [
        "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS token VARCHAR",
        "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS permission_level VARCHAR DEFAULT 'photos_stream'",
        "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS invitee_id INTEGER",
        "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP",
        "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS responded_at TIMESTAMP",
        "ALTER TABLE camera_access ADD COLUMN IF NOT EXISTS permission_level VARCHAR DEFAULT 'photos_stream'",
        "ALTER TABLE camera_invitations ALTER COLUMN invitee_id DROP NOT NULL",
        "ALTER TABLE camera_invitations ALTER COLUMN inviter_id DROP NOT NULL",
    ]
    for sql in sqls:
        try:
            db.execute(text(sql))
            db.commit()
            results.append({"sql": sql, "ok": True})
        except Exception as e:
            db.rollback()
            results.append({"sql": sql, "ok": False, "err": str(e)[:100]})
    return {"results": results}
