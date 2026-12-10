"""組織與職務管理 API（子專案 4A）。授權一律用 engine.can_manage／can_org；寫入走 permissions/。"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from audit import log_action
from auth import get_current_user
from database import get_db
from models import CameraGrant, CameraOwnership, Organization, OrgJobRole, ResellerCustomer, User
from permissions import org_roles
from permissions.engine import can_manage, check_user_and_org, member_actions
from permissions.writes import InvariantError as WritesInvariant
from permissions.writes import add_reseller_customer, create_org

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
    members = db.query(User).filter(User.org_id == o.id).order_by(User.id).all()
    body = _org_row(db, o)
    body["members"] = [{"id": m.id, "username": m.username, "email": m.email, "full_name": m.full_name,
                        "is_active": bool(m.is_active), "job_role_id": m.job_role_id,
                        "job_role_name": _role_name(db, m.job_role_id)} for m in members]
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
    body["grants"] = [{"id": g.id, "camera_id": g.camera_id, "level": g.level,
                       "granted_by_org_id": g.granted_by_org_id, "source": g.source,
                       "created_at": g.created_at.isoformat() if g.created_at else None}
                      for g in db.query(CameraGrant).filter(CameraGrant.org_id == o.id,
                                                            CameraGrant.revoked_at.is_(None))
                      .order_by(CameraGrant.camera_id).all()]
    return body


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
