"""組織與職務管理 API（子專案 4A）。授權一律用 engine.can_manage／can_org；寫入走 permissions/。"""
from datetime import datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from audit import log_action
from auth import get_current_user, hash_password
from config import settings
from database import get_db
from models import CameraAccess, CameraGrant, GuestGrant, InviteToken, CameraOwnership, Organization, OrgJobRole, RefreshToken, ResellerCustomer, User
from permissions import org_roles
from permissions.catalog import CAMERA_ACTIONS, TIER_FORBIDDEN, TIER_LEGACY_ROLE
from permissions.engine import can, can_manage, can_org, check_user_and_org, member_actions, visible_camera_ids
from permissions.writes import InvariantError as WritesInvariant
from permissions.writes import (active_guest_grant, add_reseller_customer, create_org, get_or_create_admin_org,
                                grant_camera, revoke_grant, revoke_guest, set_ownership)
from services.billing_v2 import assert_camera_unlocked

router = APIRouter(prefix="/orgs", tags=["orgs"])
cam_router = APIRouter(tags=["orgs"])

_DENY_MSG = {
    "job_role_denies": "你的職務沒有這項權限",
    "other_org": "不能管理其他組織",
    "no_org": "帳號不屬於任何組織",
    "job_role_mismatch": "帳號的職務設定有問題，請聯絡平台管理員",
}


def _invariant(db: Session, fn, *a, **kw):
    """呼叫 permissions 寫入函式，把不變條件錯誤轉成 400（先 rollback，避免半套寫入殘留）。"""
    try:
        return fn(db, *a, **kw)
    except (org_roles.InvariantError, WritesInvariant) as e:
        db.rollback()
        raise HTTPException(400, str(e))


def _actor(db: Session, user: User):
    org, problem = check_user_and_org(db, user)
    if problem or org is None:
        raise HTTPException(403, _DENY_MSG["no_org"])
    return org, (member_actions(db, user, org) or frozenset())


def _get_org_or_404(db: Session, org_id: int) -> Organization:
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "組織不存在")
    return org


def _require_manage(db: Session, user: User, action: str, org_id: int) -> Organization:
    target = _get_org_or_404(db, org_id)
    d = can_manage(db, user, action, org_id)
    if not d.allowed:
        raise HTTPException(403, _DENY_MSG.get(d.reason, "沒有權限"))
    return target


def _visible_org_ids(db: Session, user: User) -> Optional[set]:
    """None＝全部（平台成員）。二房東：自己＋客戶；客戶：自己。"""
    org, _acts = _actor(db, user)
    if org.tier == "admin":
        return None
    ids = {org.id}
    if org.tier == "reseller":
        ids |= {rc.end_user_org_id for rc in db.query(ResellerCustomer)
                .filter(ResellerCustomer.reseller_org_id == org.id).all()}
    return ids


def _require_visible(db: Session, user: User, org_id: int) -> Organization:
    vis = _visible_org_ids(db, user)
    if vis is not None and org_id not in vis:
        raise HTTPException(404, "組織不存在")
    o = _get_org_or_404(db, org_id)
    if o.merged_into_id is not None:
        raise HTTPException(404, "組織不存在")
    return o


def _role_name(db: Session, role_id: Optional[int]) -> Optional[str]:
    r = db.get(OrgJobRole, role_id) if role_id else None
    return r.name if r else None


def _member_out(db: Session, m: User) -> dict:
    return {"id": m.id, "username": m.username, "email": m.email, "full_name": m.full_name,
            "is_active": bool(m.is_active), "job_role_id": m.job_role_id,
            "job_role_name": _role_name(db, m.job_role_id)}


def _org_row(db: Session, o: Organization) -> dict:
    return {
        "id": o.id, "name": o.name, "tier": o.tier, "status": o.status,
        "member_count": db.query(User).filter(User.org_id == o.id).count(),
        "role_count": db.query(OrgJobRole).filter(OrgJobRole.org_id == o.id).count(),
        "owned_camera_count": db.query(CameraOwnership).filter(CameraOwnership.reseller_org_id == o.id).count(),
        "granted_camera_count": db.query(CameraGrant).filter(
            CameraGrant.org_id == o.id, CameraGrant.revoked_at.is_(None)).count(),
    }


@router.get("")
def list_orgs(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    vis = _visible_org_ids(db, user)
    q = db.query(Organization).filter(Organization.merged_into_id.is_(None))
    if vis is not None:
        q = q.filter(Organization.id.in_(vis))
    order = {"admin": 0, "reseller": 1, "end_user": 2}
    rows = sorted(q.all(), key=lambda o: (order.get(o.tier, 9), o.name))
    return [_org_row(db, o) for o in rows]


@router.get("/{org_id}")
def get_org(org_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    o = _require_visible(db, user, org_id)
    body = _org_row(db, o)
    # 成員清單要有該組織的 members 權限；沒有就回空清單（保留欄位形狀）
    if can_manage(db, user, "members", o.id).allowed:
        members = db.query(User).filter(User.org_id == o.id).order_by(User.id).all()
        body["members"] = [_member_out(db, m) for m in members]
    else:
        body["members"] = []
    vis = _visible_org_ids(db, user)
    def _named(ids):
        return [{"id": x.id, "name": x.name} for x in db.query(Organization)
                .filter(Organization.id.in_(ids)).order_by(Organization.name).all()
                if vis is None or x.id in vis]
    body["customers"] = _named([rc.end_user_org_id for rc in db.query(ResellerCustomer)
                                .filter(ResellerCustomer.reseller_org_id == o.id).all()])
    body["resellers"] = [{"id": x.id, "name": x.name} for x in db.query(Organization).filter(
        Organization.id.in_([rc.reseller_org_id for rc in db.query(ResellerCustomer)
                             .filter(ResellerCustomer.end_user_org_id == o.id).all()])).order_by(Organization.name).all()
        if vis is None or x.id in vis]
    body["owned_cameras"] = [{"camera_id": r.camera_id, "source": r.source}
                             for r in db.query(CameraOwnership).filter(CameraOwnership.reseller_org_id == o.id)
                             .order_by(CameraOwnership.camera_id).all()]
    grants_q = db.query(CameraGrant).filter(CameraGrant.org_id == o.id, CameraGrant.revoked_at.is_(None))
    granter = _grant_view_filter(db, user, o.id)
    if granter is not None:
        grants_q = grants_q.filter(CameraGrant.granted_by_org_id == granter)
    body["grants"] = [{"id": g.id, "camera_id": g.camera_id, "level": g.level,
                       "granted_by_org_id": g.granted_by_org_id, "source": g.source,
                       "created_at": g.created_at.isoformat() if g.created_at else None}
                      for g in grants_q.order_by(CameraGrant.camera_id).all()]
    return body


def _grant_view_filter(db: Session, user: User, org_id: int) -> Optional[int]:
    """看某組織收到的授權時的範圍。None＝全部（平台成員、或看自己組織）；
    否則回傳操作者自己的組織 id，只能看自己發出的授權（避免二房東看到其他二房東對同一客戶的授權）。"""
    actor_org, _acts = _actor(db, user)
    if actor_org.tier == "admin" or actor_org.id == org_id:
        return None
    return actor_org.id


class OrgCreate(BaseModel):
    name: str
    tier: Literal["reseller", "end_user", "admin"]


@router.post("", status_code=201)
def create_org_api(body: OrgCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    org, acts = _actor(db, user)
    if body.tier == "admin":
        raise HTTPException(400, "平台組織只能有一個")
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "組織名稱不能空白")
    if "members" not in acts or org.tier == "end_user" or (org.tier == "reseller" and body.tier != "end_user"):
        raise HTTPException(403, "沒有建立這種組織的權限")
    new = _invariant(db, create_org, name, body.tier, created_by=user.id)
    if org.tier == "reseller":
        _invariant(db, add_reseller_customer, org.id, new.id, created_by=user.id)
    log_action(db, user, "org.create", "organization", new.id, f"tier={new.tier} name={new.name}")
    db.commit()
    return _org_row(db, new)


class OrgPatch(BaseModel):
    name: Optional[str] = None
    status: Optional[Literal["active", "disabled"]] = None


@router.patch("/{org_id}")
def patch_org(org_id: int, body: OrgPatch, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    org, acts = _actor(db, user)
    if org.tier != "admin" or "members" not in acts:
        raise HTTPException(403, "只有平台管理員可以修改組織")
    o = _get_org_or_404(db, org_id)
    if body.status == "disabled" and o.tier == "admin":
        raise HTTPException(400, "平台組織不能停用")
    changes = []
    if body.name is not None:
        if not body.name.strip():
            raise HTTPException(400, "組織名稱不能空白")
        o.name = body.name.strip(); changes.append(f"name={o.name}")
    if body.status is not None:
        o.status = body.status; changes.append(f"status={o.status}")
    log_action(db, user, "org.update", "organization", o.id, " ".join(changes))
    db.commit()
    return _org_row(db, o)


# ───────────── 組織職務 ─────────────

def _role_out(db: Session, r: OrgJobRole) -> dict:
    org = db.get(Organization, r.org_id)
    return {"id": r.id, "name": r.name, "description": r.description, "template_key": r.template_key,
            "actions": sorted(org_roles.actions_now(db, r.id)),
            "member_count": org_roles.member_count(db, r.id), "locked": org_roles.is_locked(r),
            # 暫時防護（子專案 4A I1）：前端下拉只列 assignable 的職務
            "assignable": org_roles.is_assignable_tier_role(db, org, r)}


def _role_or_404(db: Session, org_id: int, role_id: int) -> OrgJobRole:
    r = db.get(OrgJobRole, role_id)
    if r is None or r.org_id != org_id:
        raise HTTPException(404, "職務不存在")
    return r


@router.get("/{org_id}/job-roles")
def list_job_roles(org_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    o = _get_org_or_404(db, org_id)
    # 能管職務或能管成員者可看（成員下拉選單需要）
    if not (can_manage(db, user, "roles", org_id).allowed or can_manage(db, user, "members", org_id).allowed):
        raise HTTPException(403, _DENY_MSG["other_org"])
    roles = db.query(OrgJobRole).filter(OrgJobRole.org_id == o.id).order_by(OrgJobRole.id).all()
    return {"org_id": o.id, "tier": o.tier, "forbidden": sorted(TIER_FORBIDDEN[o.tier]),
            "roles": [_role_out(db, r) for r in roles]}


class RoleCreate(BaseModel):
    name: str
    description: Optional[str] = None
    copy_from_id: Optional[int] = None


@router.post("/{org_id}/job-roles", status_code=201)
def create_job_role(org_id: int, body: RoleCreate, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    o = _require_manage(db, user, "roles", org_id)
    _org, acts = _actor(db, user)
    src = _role_or_404(db, org_id, body.copy_from_id) if body.copy_from_id else None
    if src is not None and not org_roles.actions_now(db, src.id) <= acts:
        raise HTTPException(403, "不能複製比自己權限大的職務")
    r = _invariant(db, org_roles.create_role, o, body.name, description=body.description,
                   copy_from=src, by=user.id)
    log_action(db, user, "job_role.create", "org_job_role", r.id,
               f"org={o.id} name={r.name} copy_from={body.copy_from_id}")
    db.commit()
    return _role_out(db, r)


class RolePatch(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    actions: Optional[list[str]] = None


@router.patch("/{org_id}/job-roles/{role_id}")
def patch_job_role(org_id: int, role_id: int, body: RolePatch, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    o = _require_manage(db, user, "roles", org_id)
    r = _role_or_404(db, org_id, role_id)
    before = org_roles.actions_now(db, r.id)
    if body.actions is not None:
        _org, acts = _actor(db, user)
        # 層級禁止的動作交給 update_role 回 400，這裡只檢查越權（403）
        added = frozenset(body.actions) - before - frozenset(TIER_FORBIDDEN[o.tier])
        if not added <= acts:
            raise HTTPException(403, f"不能加上你自己沒有的權限：{', '.join(sorted(added - acts))}")
    _invariant(db, org_roles.update_role, r, name=body.name, description=body.description,
               actions=body.actions, by=user.id)
    after = org_roles.actions_now(db, r.id)
    log_action(db, user, "job_role.update", "org_job_role", r.id,
               f"org={org_id} name={r.name} +{sorted(after - before)} -{sorted(before - after)}")
    db.commit()
    return _role_out(db, r)


@router.delete("/{org_id}/job-roles/{role_id}")
def delete_job_role(org_id: int, role_id: int, move_to: Optional[int] = None,
                    db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _require_manage(db, user, "roles", org_id)
    r = _role_or_404(db, org_id, role_id)
    target = _role_or_404(db, org_id, move_to) if move_to else None
    if target is not None:
        _org, acts = _actor(db, user)
        if not org_roles.actions_now(db, target.id) <= acts:
            raise HTTPException(403, "不能把成員改成比自己權限大的職務")
    name = r.name
    moved = _invariant(db, org_roles.delete_role, r, move_to=target, by=user.id)
    log_action(db, user, "job_role.delete", "org_job_role", role_id,
               f"org={org_id} name={name} moved={moved} to={move_to}")
    db.commit()
    return {"ok": True, "moved": moved}


# ───────────── 成員 ─────────────

MIN_PASSWORD_LENGTH = 8


def _member_or_404(db: Session, org_id: int, user_id: int) -> User:
    m = db.get(User, user_id)
    if m is None or m.org_id != org_id:
        raise HTTPException(404, "成員不存在")
    return m


def _assignable_role(db: Session, user: User, org_id: int, role_id: int) -> OrgJobRole:
    """職務必須屬於該組織，而且不能比操作者自己的權限大。"""
    r = _role_or_404(db, org_id, role_id)
    _org, acts = _actor(db, user)
    if not org_roles.actions_now(db, r.id) <= acts:
        raise HTTPException(403, "不能指派比自己權限大的職務")
    return r


def _sync_camera_binding(db: Session, m: User, org: Organization, from_tier: str | None = None) -> None:
    """Camera Backend 綁定跟著組織層級走。
    平台成員沿用既有啟用中平台成員的綁定（才看得到相機）；只有「從平台移出」才清掉，
    避免前平台帳號仍能以平台身分取得 Camera Backend token。
    非平台組織之間移動不動綁定（那是 reseller／終端使用者自己的綁定）。
    from_tier：來源組織層級；新增成員時為 None。"""
    if org.tier == "admin":
        src = (db.query(User).filter(User.org_id == org.id, User.id != m.id,
                                     User.camera_email.isnot(None),
                                     User.is_active.is_(True)).order_by(User.id).first())
        if src is not None:
            m.camera_email, m.camera_user_id = src.camera_email, src.camera_user_id
    elif from_tier == "admin":
        m.camera_email, m.camera_user_id = None, None


class MemberCreate(BaseModel):
    username: str
    email: str
    password: str
    full_name: Optional[str] = None
    job_role_id: int


@router.post("/{org_id}/members", status_code=201)
def create_member(org_id: int, body: MemberCreate, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    o = _require_manage(db, user, "members", org_id)
    role = _assignable_role(db, user, org_id, body.job_role_id)
    username = body.username.strip()
    email = (body.email or "").strip().casefold()
    if not username or not email:
        raise HTTPException(400, "帳號與 Email 不能空白")
    if len(body.password or "") < MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"密碼至少需要 {MIN_PASSWORD_LENGTH} 個字元")
    if db.query(User).filter(User.username == username).first():
        raise HTTPException(409, "這個帳號名稱已經被使用")
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(409, "這個 Email 已經有帳號，屬於其他組織。要移過來請聯絡平台管理員")
    m = User(username=username, email=email, full_name=(body.full_name or "").strip() or None,
             hashed_password=hash_password(body.password), role=TIER_LEGACY_ROLE[o.tier],
             is_active=True, created_by=user.id)
    _sync_camera_binding(db, m, o)
    db.add(m)
    db.flush()
    _invariant(db, org_roles.assign_member, m, o, role)
    log_action(db, user, "member.create", "user", m.id, f"org={o.id} role={role.name}")
    db.commit()
    return _member_out(db, m)


class MemberPatch(BaseModel):
    job_role_id: int


def _require_not_stronger(db: Session, user: User, m: User) -> None:
    """目標成員目前職務的權限必須是操作者自己權限的子集（平台系統管理員自然通過）。"""
    _org, acts = _actor(db, user)
    target = org_roles.actions_now(db, m.job_role_id) if m.job_role_id else frozenset()
    if not target <= acts:
        raise HTTPException(403, "不能管理權限比自己大的成員")


@router.patch("/{org_id}/members/{user_id}")
def patch_member(org_id: int, user_id: int, body: MemberPatch, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    o = _require_manage(db, user, "members", org_id)
    m = _member_or_404(db, org_id, user_id)
    _require_not_stronger(db, user, m)
    role = _assignable_role(db, user, org_id, body.job_role_id)
    old = _role_name(db, m.job_role_id)
    _invariant(db, org_roles.assign_member, m, o, role)
    log_action(db, user, "member.role", "user", m.id, f"org={o.id} {old} -> {role.name}")
    db.commit()
    return _member_out(db, m)


def _revoke_refresh_tokens(db: Session, m: User) -> None:
    for t in db.query(RefreshToken).filter(RefreshToken.user_id == m.id,
                                           RefreshToken.revoked == False).all():  # noqa: E712
        t.revoked = True


def _set_active(org_id: int, user_id: int, active: bool, db: Session, user: User) -> dict:
    _require_manage(db, user, "members", org_id)
    m = _member_or_404(db, org_id, user_id)
    _require_not_stronger(db, user, m)
    _invariant(db, org_roles.set_active, m, active)
    if not active:
        # 停用即撤銷所有 refresh token，避免已登入的人繼續換票
        _revoke_refresh_tokens(db, m)
    log_action(db, user, "member.activate" if active else "member.deactivate", "user", m.id, f"org={org_id}")
    db.commit()
    return _member_out(db, m)


@router.post("/{org_id}/members/{user_id}/deactivate")
def deactivate_member(org_id: int, user_id: int, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    return _set_active(org_id, user_id, False, db, user)


@router.post("/{org_id}/members/{user_id}/activate")
def activate_member(org_id: int, user_id: int, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    return _set_active(org_id, user_id, True, db, user)


@router.post("/{org_id}/members/{user_id}/transfer")
def transfer_member(org_id: int, user_id: int, body: MemberPatch, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    org, acts = _actor(db, user)
    if org.tier != "admin" or "members" not in acts:
        raise HTTPException(403, "只有平台管理員可以把帳號移到其他組織")
    target = _get_org_or_404(db, org_id)
    m = db.get(User, user_id)
    if m is None:
        raise HTTPException(404, "帳號不存在")
    # 只有平台管理員能呼叫，搬移本身是平台的特權，所以不需要像新增／改職務那樣檢查越權
    role = _role_or_404(db, org_id, body.job_role_id)
    from_org = m.org_id
    src_org = db.get(Organization, from_org) if from_org else None
    from_tier = src_org.tier if src_org else None
    # 舊表同步依每個帳號的 camera_access 推導組織授權與相機歸屬：帳號一搬，授權／歸屬會跟著人走。
    # 非邀請連結來源的列（被授權或授權別人，判斷同 permissions.sync._is_link）要先由管理員處理
    if db.query(CameraAccess).filter(
            (CameraAccess.user_id == m.id) | (CameraAccess.granted_by == m.id),
            CameraAccess.invitation_id.is_(None) | (CameraAccess.invitation_id == 0)).first():
        raise HTTPException(400, "這個帳號還有相機分享（被分享或分享給別人），請先處理這些相機分享再移動組織")
    _invariant(db, org_roles.assign_member, m, target, role)
    # 舊欄位 reseller_id 會讓同步替（舊二房東, 新組織）補客戶關係，搬移時一律清掉
    m.reseller_id = None
    _sync_camera_binding(db, m, target, from_tier)
    if from_tier != target.tier:
        # 組織層級變了（舊角色欄位跟著變），撤銷 refresh token，讓他重新登入取得新身分
        _revoke_refresh_tokens(db, m)
    log_action(db, user, "member.transfer", "user", m.id, f"org {from_org} -> {target.id} role={role.name}")
    db.commit()
    return _member_out(db, m)


class OrgInviteCreate(BaseModel):
    email: Optional[str] = None
    job_role_id: int
    expires_hours: int = 168


@router.get("/{org_id}/members/{user_id}/effective")
def member_effective(org_id: int, user_id: int, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """成員實際可用的相機與動作。本人可看自己；看別人需要該組織的 members 權限。"""
    if user.id != user_id:
        _require_manage(db, user, "members", org_id)
    m = _member_or_404(db, org_id, user_id)
    o = _get_org_or_404(db, org_id)
    if o.tier == "admin":
        acts = member_actions(db, m, o) or frozenset()
        return {"user_id": m.id, "all_cameras": True, "actions": [a for a in CAMERA_ACTIONS if a in acts]}
    cams = []
    cam_ids = visible_camera_ids(db, m) or set()
    granter = _grant_view_filter(db, user, org_id)
    if granter is not None:
        # 二房東看客戶成員：只列自己授權給該組織的相機，不揭露其他二房東的授權與成員的個人分享
        cam_ids &= {g.camera_id for g in db.query(CameraGrant).filter(
            CameraGrant.org_id == org_id, CameraGrant.granted_by_org_id == granter,
            CameraGrant.revoked_at.is_(None)).all()}
    for cid in sorted(cam_ids):
        allowed = [a for a in CAMERA_ACTIONS if can(db, m, a, cid).allowed]
        if allowed:
            cams.append({"camera_id": cid, "relation": can(db, m, "view", cid).relation, "actions": allowed})
    return {"user_id": m.id, "all_cameras": False, "cameras": cams}


def _invite_out(db: Session, inv: InviteToken) -> dict:
    return {"id": inv.id, "token": inv.token, "invite_url": f"{settings.FRONTEND_URL}/invite/{inv.token}",
            "email": inv.email, "job_role_id": inv.job_role_id, "job_role_name": _role_name(db, inv.job_role_id),
            "status": inv.status, "expires_at": inv.expires_at.isoformat() if inv.expires_at else None,
            "created_at": inv.created_at.isoformat() if inv.created_at else None}


@router.post("/{org_id}/invites", status_code=201)
def create_org_invite(org_id: int, body: OrgInviteCreate, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    o = _require_manage(db, user, "members", org_id)
    role = _assignable_role(db, user, org_id, body.job_role_id)
    try:  # 暫時防護（子專案 4A I1）：舊閘門改走 engine 後移除
        org_roles.assert_assignable_tier_role(db, o, role)
    except org_roles.InvariantError as e:
        raise HTTPException(400, str(e))
    if not 1 <= body.expires_hours <= 720:
        raise HTTPException(400, "有效期限要在 1 小時到 30 天之間")
    email = (body.email or "").strip().casefold() or None
    inv = InviteToken(reseller_id=user.id, org_id=o.id, job_role_id=role.id, email=email,
                      intended_role=TIER_LEGACY_ROLE[o.tier],
                      expires_at=datetime.utcnow() + timedelta(hours=body.expires_hours))
    db.add(inv)
    db.flush()
    log_action(db, user, "org_invite.create", "invite_token", inv.id, f"org={o.id} role={role.name} email={email}")
    db.commit()
    return _invite_out(db, inv)


@router.get("/{org_id}/invites")
def list_org_invites(org_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _require_manage(db, user, "members", org_id)
    now = datetime.utcnow()
    db.query(InviteToken).filter(InviteToken.org_id == org_id, InviteToken.status == "pending",
                                 InviteToken.expires_at < now).update({"status": "expired"})
    db.commit()
    rows = db.query(InviteToken).filter(InviteToken.org_id == org_id, InviteToken.status == "pending") \
        .order_by(InviteToken.created_at.desc()).all()
    return [_invite_out(db, i) for i in rows]


@router.delete("/{org_id}/invites/{token}")
def revoke_org_invite(org_id: int, token: str, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    _require_manage(db, user, "members", org_id)
    inv = db.query(InviteToken).filter(InviteToken.token == token, InviteToken.org_id == org_id,
                                       InviteToken.status == "pending").first()
    if inv is None:
        raise HTTPException(404, "邀請不存在或已失效")
    inv.status = "revoked"
    log_action(db, user, "org_invite.revoke", "invite_token", inv.id, f"org={org_id}")
    db.commit()
    return {"ok": True}


# ── 跨組織授權、客戶關係、相機歸屬（決策 9：API 寫入的授權不被舊表同步覆寫）──

_GRANT_DENY = {
    "not_owner": "這台相機不是你負責的", "not_customer": "對方不是你的客戶組織",
    "target_not_end_user": "只能授權給客戶組織", "target_disabled": "客戶組織已停用",
}


class GrantCreate(BaseModel):
    camera_id: int
    level: Literal["stream_only", "photos_stream", "full"]


@router.post("/{org_id}/grants", status_code=201)
def create_grant(org_id: int, body: GrantCreate, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    _get_org_or_404(db, org_id)
    d = can_org(db, user, "grant", target_org_id=org_id, camera_id=body.camera_id)
    if not d.allowed:
        raise HTTPException(403, _GRANT_DENY.get(d.reason, _DENY_MSG.get(d.reason, "沒有授權權限")))
    # 計費 v2：鎖定的相機不可再授權出去（與舊 /users 分配相機一致；平台管理員豁免）。
    # camera_id 在 body 裡，計費閘門的路由盤點看不到，所以由這裡自己擋。
    assert_camera_unlocked(db, user, body.camera_id)
    actor_org, _acts = _actor(db, user)
    g = _invariant(db, grant_camera, body.camera_id, org_id, actor_org.id, body.level,
                   created_by=user.id, source="manual")
    log_action(db, user, "grant.upsert", "camera_grant", g.id,
               f"camera={body.camera_id} org={org_id} level={body.level}")
    db.commit()
    return {"id": g.id, "camera_id": g.camera_id, "org_id": g.org_id, "level": g.level,
            "granted_by_org_id": g.granted_by_org_id, "source": g.source}


@router.delete("/{org_id}/grants/{grant_id}")
def delete_grant(org_id: int, grant_id: int, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    g = db.get(CameraGrant, grant_id)
    if g is None or g.org_id != org_id or g.revoked_at is not None:
        raise HTTPException(404, "授權不存在")
    actor_org, acts = _actor(db, user)
    if "grant" not in acts or (actor_org.tier != "admin" and actor_org.id != g.granted_by_org_id):
        raise HTTPException(403, "只有授權方可以撤銷")
    g.source = "manual"  # 標記為 API 管理，同步不再補回
    revoke_grant(db, g, "manual_revoke")
    log_action(db, user, "grant.revoke", "camera_grant", g.id, f"camera={g.camera_id} org={org_id}")
    db.commit()
    return {"ok": True}


def _require_platform(db: Session, user: User, action: str) -> None:
    org, acts = _actor(db, user)
    if org.tier != "admin" or action not in acts:
        raise HTTPException(403, "只有平台管理員可以執行")


@router.post("/{reseller_org_id}/customers/{end_user_org_id}", status_code=201)
def add_customer(reseller_org_id: int, end_user_org_id: int, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    _require_platform(db, user, "members")
    _get_org_or_404(db, reseller_org_id)
    _get_org_or_404(db, end_user_org_id)
    created = _invariant(db, add_reseller_customer, reseller_org_id, end_user_org_id, created_by=user.id)
    log_action(db, user, "customer.add", "organization", end_user_org_id, f"reseller={reseller_org_id}")
    db.commit()
    return {"ok": True, "created": created}


@router.delete("/{reseller_org_id}/customers/{end_user_org_id}")
def remove_customer(reseller_org_id: int, end_user_org_id: int, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    _require_platform(db, user, "members")
    rc = db.query(ResellerCustomer).filter_by(reseller_org_id=reseller_org_id,
                                              end_user_org_id=end_user_org_id).first()
    if rc is None:
        raise HTTPException(404, "客戶關係不存在")
    if db.query(CameraGrant).filter(CameraGrant.org_id == end_user_org_id,
                                    CameraGrant.granted_by_org_id == reseller_org_id,
                                    CameraGrant.revoked_at.is_(None)).first():
        raise HTTPException(400, "請先撤銷這個二房東授權給該客戶的相機")
    # 舊欄位 reseller_id 會讓同步把客戶關係補回來，一併清掉
    reseller_user_ids = [u.id for u in db.query(User).filter(User.org_id == reseller_org_id).all()]
    for u in db.query(User).filter(User.org_id == end_user_org_id, User.reseller_id.in_(reseller_user_ids)).all():
        u.reseller_id = None
    db.delete(rc)
    log_action(db, user, "customer.remove", "organization", end_user_org_id, f"reseller={reseller_org_id}")
    db.commit()
    return {"ok": True}


class OwnershipBody(BaseModel):
    reseller_org_id: Optional[int] = None


@cam_router.put("/camera-ownership/{camera_id}")
def put_ownership(camera_id: int, body: OwnershipBody, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    _require_platform(db, user, "grant")
    prev = db.get(CameraOwnership, camera_id)
    prev_org = prev.reseller_org_id if prev else None
    _invariant(db, set_ownership, camera_id, body.reseller_org_id, source="manual", by=user.id)
    # 主規格不變條件：授權方只能是平台或目前的負責二房東。換手後舊二房東發出的授權一律撤銷，
    # 並標成 manual，讓舊表同步不再補回（engine 不會再檢查授權方，不撤銷的話舊二房東的客戶會繼續看得到）
    keep = {get_or_create_admin_org(db).id, body.reseller_org_id}
    stale = db.query(CameraGrant).filter(CameraGrant.camera_id == camera_id,
                                         CameraGrant.revoked_at.is_(None)).all()
    revoked = 0
    for g in stale:
        if g.granted_by_org_id in keep:
            continue
        g.source = "manual"
        revoke_grant(db, g, "ownership_changed")
        revoked += 1
    log_action(db, user, "camera.ownership", "camera", camera_id,
               f"{prev_org} -> {body.reseller_org_id} revoked_grants={revoked}")
    db.commit()
    return {"camera_id": camera_id, "reseller_org_id": body.reseller_org_id, "source": "manual",
            "previous_reseller_org_id": prev_org, "revoked_grants": revoked}


@cam_router.get("/camera-overview")
def camera_overview(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """相機總覽（負責單位、授權、訪客數），限平台成員。"""
    org, _acts = _actor(db, user)
    if org.tier != "admin":
        raise HTTPException(403, "只有平台成員可以看相機總覽")
    cams: dict = {}

    def _cam(cid):
        return cams.setdefault(cid, {"camera_id": cid, "owner_org_id": None, "owner_source": None,
                                     "grants": [], "guest_count": 0})
    for o in db.query(CameraOwnership).all():
        c = _cam(o.camera_id)
        c["owner_org_id"], c["owner_source"] = o.reseller_org_id, o.source
    for g in db.query(CameraGrant).filter(CameraGrant.revoked_at.is_(None)).order_by(CameraGrant.org_id).all():
        _cam(g.camera_id)["grants"].append({"org_id": g.org_id, "level": g.level, "source": g.source,
                                           "granted_by_org_id": g.granted_by_org_id})
    for gg in db.query(GuestGrant).filter(GuestGrant.revoked_at.is_(None)).all():
        _cam(gg.camera_id)["guest_count"] += 1
    orgs = {str(o.id): {"name": o.name, "tier": o.tier} for o in db.query(Organization).all()}
    return {"orgs": orgs, "cameras": [cams[k] for k in sorted(cams)]}


def _require_platform_member(db: Session, user: User, msg: str = "只有平台成員可以看相機總覽") -> None:
    org, _acts = _actor(db, user)
    if org.tier != "admin":
        raise HTTPException(403, msg)


@cam_router.get("/camera-overview/{camera_id}/guests")
def camera_guests(camera_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """這台相機的訪客（透過分享連結或沒有組織的帳號），限平台成員。"""
    _require_platform_member(db, user)
    rows = (db.query(GuestGrant, User).join(User, User.id == GuestGrant.user_id)
            .filter(GuestGrant.camera_id == camera_id, GuestGrant.revoked_at.is_(None))
            .order_by(GuestGrant.created_at, GuestGrant.id).all())
    return [{"user_id": u.id, "username": u.username, "full_name": u.full_name, "level": g.level,
             "invitation_id": g.invitation_id,
             "created_at": g.created_at.isoformat() if g.created_at else None} for g, u in rows]


@cam_router.delete("/camera-overview/{camera_id}/guests/{user_id}")
def revoke_camera_guest(camera_id: int, user_id: int, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """撤銷訪客：刪掉推導出這筆訪客授權的舊表列（否則下一輪同步會補回），再撤銷訪客授權。"""
    _require_platform_member(db, user, "只有平台成員可以撤銷訪客")
    _require_platform(db, user, "grant")  # 寫入動作要職務有 grant，不只是平台成員
    gg = active_guest_grant(db, camera_id, user_id)
    if gg is None:
        raise HTTPException(404, "這台相機沒有這位訪客")
    guest = db.get(User, user_id)
    # 自我授權列（granted_by == user_id）同步時不當訪客來源，不能刪
    q = db.query(CameraAccess).filter(CameraAccess.camera_id == camera_id, CameraAccess.user_id == user_id,
                                      CameraAccess.granted_by != CameraAccess.user_id)
    if guest is not None and guest.org_id is not None:
        q = q.filter(CameraAccess.invitation_id.isnot(None), CameraAccess.invitation_id != 0)
    removed = 0
    for a in q.all():
        db.delete(a)
        removed += 1
    revoke_guest(db, gg, "manual_revoke")
    log_action(db, user, "guest.revoke", "camera", camera_id, f"user={user_id} rows={removed}")
    db.commit()
    return {"ok": True, "removed_access_rows": removed}
