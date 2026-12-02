"""組織制權限判斷（規格 §4）。所有閘門最後都問這裡；本子專案只在影子比對中呼叫。

can()：跟某台相機有關的動作。can_org()：跟相機無關的組織動作（Task 5）。
查不到資料一律拒絕（fail-closed），reason 寫明原因，給差異紀錄與除錯用。
"""
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from models import CameraGrant, CameraOwnership, GuestGrant, Organization, User
from permissions.catalog import (
    CAMERA_ACTIONS, GUEST_ACTIONS, JOB_ROLE_TIER, LEVEL_ACTIONS, role_actions,
)
from services.billing_v2 import locked_camera_ids


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    relation: Optional[str] = None


def _deny(reason: str, relation: Optional[str] = None) -> Decision:
    return Decision(False, reason, relation)


def _org_of(db: Session, user: User) -> Optional[Organization]:
    return db.get(Organization, user.org_id) if user.org_id else None


def _member_actions(db: Session, user: User, org: Organization) -> Optional[frozenset]:
    """組織成員的職務動作；職務與組織層級不符 → None（fail-closed）。"""
    if not user.job_role or JOB_ROLE_TIER.get(user.job_role) != org.tier:
        return None
    return role_actions(db, user.job_role)


def _owned_by(db: Session, camera_id: int, org_id: int) -> bool:
    row = db.get(CameraOwnership, int(camera_id))
    return row is not None and row.reseller_org_id == org_id


def _active_org_grant(db: Session, camera_id: int, org_id: int) -> Optional[CameraGrant]:
    return db.query(CameraGrant).filter(
        CameraGrant.camera_id == int(camera_id), CameraGrant.org_id == org_id,
        CameraGrant.revoked_at.is_(None)).first()


def _active_guest(db: Session, camera_id: int, user_id: int) -> Optional[GuestGrant]:
    return db.query(GuestGrant).filter(
        GuestGrant.camera_id == int(camera_id), GuestGrant.user_id == user_id,
        GuestGrant.revoked_at.is_(None)).first()


def _check_user_and_org(db: Session, user: Optional[User]):
    """回傳 (org, 拒絕原因)。原因為 None 表示帳號與組織狀態正常。"""
    if user is None or not user.is_active:  # NULL 也視為停用（fail-closed）
        return None, "user_inactive"
    org = _org_of(db, user)
    if user.org_id and org is None:
        return None, "org_missing"
    if org is not None and org.status != "active":
        return org, "org_disabled"
    return org, None


def can(db: Session, user: Optional[User], action: str, camera_id: int) -> Decision:
    if action not in CAMERA_ACTIONS:
        return _deny(f"unknown_action:{action}")
    org, problem = _check_user_and_org(db, user)
    if problem:
        return _deny(problem)
    is_platform = org is not None and org.tier == "admin"
    if not is_platform and int(camera_id) in locked_camera_ids(db):
        return _deny("camera_locked")

    # 平台與負責代理商：沒有授權上限，只看職務
    if is_platform or (org is not None and org.tier == "reseller" and _owned_by(db, camera_id, org.id)):
        relation = "platform" if is_platform else "owner_reseller"
        if action == "engineering" and not is_platform:
            return _deny("engineering_platform_only", relation)
        acts = _member_actions(db, user, org)
        if acts is None:
            return _deny("job_role_mismatch", relation)
        return Decision(action in acts, "ok" if action in acts else "job_role_denies", relation)

    # 有上限的路徑：客戶授權（職務 ∩ 授權等級）、訪客授權（固定三項 ∩ 授權等級），任一條放行即可
    paths = []
    customer_mismatch = False
    if org is not None and org.tier == "end_user":
        g = _active_org_grant(db, camera_id, org.id)
        if g is not None:
            acts = _member_actions(db, user, org)
            if acts is None:
                customer_mismatch = True  # 只跳過客戶路徑，不擋訪客路徑（兩條路徑取聯集）
            else:
                paths.append(("customer", acts & LEVEL_ACTIONS.get(g.level, frozenset())))
    gg = _active_guest(db, camera_id, user.id)
    if gg is not None:
        paths.append(("guest", GUEST_ACTIONS & LEVEL_ACTIONS.get(gg.level, frozenset())))
    if not paths:
        return _deny("job_role_mismatch", "customer") if customer_mismatch else _deny("no_relation")
    if action == "device":
        return _deny("device_hard_rule", paths[0][0])
    if action == "engineering":
        return _deny("engineering_platform_only", paths[0][0])
    for relation, acts in paths:
        if action in acts:
            return Decision(True, "ok", relation)
    return _deny("level_or_job_role_denies", paths[0][0])


def visible_camera_ids(db: Session, user: User) -> Optional[set]:
    """新規則下有關係的相機（None = 全部，即 admin 組織）。只看關係，不看鎖機與職務。"""
    org, problem = _check_user_and_org(db, user)
    if problem:
        return set()
    if org is not None and org.tier == "admin":
        return None
    ids: set = set()
    if org is not None and org.tier == "reseller":
        ids |= {o.camera_id for o in db.query(CameraOwnership).filter(
            CameraOwnership.reseller_org_id == org.id).all()}
    if org is not None and org.tier == "end_user":
        ids |= {g.camera_id for g in db.query(CameraGrant).filter(
            CameraGrant.org_id == org.id, CameraGrant.revoked_at.is_(None)).all()}
    ids |= {g.camera_id for g in db.query(GuestGrant).filter(
        GuestGrant.user_id == user.id, GuestGrant.revoked_at.is_(None)).all()}
    return ids
