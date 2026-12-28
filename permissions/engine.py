"""組織制權限判斷（規格 §4）。所有閘門最後都問這裡。

can()：跟某台相機有關的動作。can_org()：跟相機無關的組織動作（Task 5）。
查不到資料一律拒絕（fail-closed），reason 寫明原因，給差異紀錄與除錯用。
"""
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from models import CameraGrant, CameraOwnership, GuestGrant, Organization, OrgJobRole, ResellerCustomer, User
from permissions.catalog import (
    CAMERA_ACTIONS, GUEST_ACTIONS, JOB_ROLE_TIER, LEVEL_ACTIONS, LEVEL_ORDER, TIER_FORBIDDEN, role_actions,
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


def member_actions(db: Session, user: User, org: Organization) -> Optional[frozenset]:
    """組織成員的職務動作。職務不屬於這個組織 → None（fail-closed）。

    子專案 4A：有 job_role_id 時讀組織自己的職務；沒有時退回範本代號（回填前的舊資料）。"""
    if user.job_role_id:
        from permissions.org_roles import role_action_set
        role = db.get(OrgJobRole, user.job_role_id)
        if role is None or role.org_id != org.id:
            return None
        return role_action_set(db, role.id) - TIER_FORBIDDEN.get(org.tier, frozenset())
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


def check_user_and_org(db: Session, user: Optional[User]):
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
    org, problem = check_user_and_org(db, user)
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
        acts = member_actions(db, user, org)
        if acts is None:
            return _deny("job_role_mismatch", relation)
        return Decision(action in acts, "ok" if action in acts else "job_role_denies", relation)

    # 有上限的路徑：客戶授權（職務 ∩ 授權等級）、訪客授權（固定三項 ∩ 授權等級），任一條放行即可
    paths = []
    customer_mismatch = False
    if org is not None and org.tier == "end_user":
        g = _active_org_grant(db, camera_id, org.id)
        if g is not None:
            acts = member_actions(db, user, org)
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
    org, problem = check_user_and_org(db, user)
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


def camera_relation(db: Session, user: User, camera_id: int) -> tuple:
    """(關係, 等級)：platform／owner_reseller 一律 full；customer、guest 取較高的授權等級；沒有關係回 (None, None)。

    只回答「這台相機怎麼來的」，給畫面標示與離開相機用；能不能做某個動作一律問 can()。"""
    org, problem = check_user_and_org(db, user)
    if problem:
        return None, None
    if org is not None and org.tier == "admin":
        return "platform", "full"
    return relations_map(db, user, only=int(camera_id)).get(int(camera_id), (None, None))


def relations_map(db: Session, user: User, only: Optional[int] = None) -> dict:
    """{camera_id: (關係, 等級)}。平台成員看得到全部，不在這裡列舉，回空字典。"""
    org, problem = check_user_and_org(db, user)
    if problem or (org is not None and org.tier == "admin"):
        return {}
    out: dict = {}

    def _rows(q, col):
        return q.filter(col == only).all() if only is not None else q.all()

    def _add(cid, relation, level):
        cur = out.get(cid)
        if cur is None or LEVEL_ORDER[level] > LEVEL_ORDER[cur[1]]:
            out[cid] = (relation, level)

    if org is not None and org.tier == "reseller":
        for o in _rows(db.query(CameraOwnership).filter(CameraOwnership.reseller_org_id == org.id),
                       CameraOwnership.camera_id):
            _add(o.camera_id, "owner_reseller", "full")
    if org is not None and org.tier == "end_user":
        for g in _rows(db.query(CameraGrant).filter(CameraGrant.org_id == org.id,
                                                    CameraGrant.revoked_at.is_(None)), CameraGrant.camera_id):
            _add(g.camera_id, "customer", g.level)
    for g in _rows(db.query(GuestGrant).filter(GuestGrant.user_id == user.id,
                                               GuestGrant.revoked_at.is_(None)), GuestGrant.camera_id):
        _add(g.camera_id, "guest", g.level)
    return out


ORG_LEVEL_ACTIONS = ("grant", "members", "billing", "pair")


def can_org(db: Session, user: Optional[User], action: str, *,
            target_org_id: Optional[int] = None, camera_id: Optional[int] = None) -> Decision:
    """組織層級動作（規格 §4.3）。pair＝配對新相機，需要職務的 device 權限。"""
    if action not in ORG_LEVEL_ACTIONS:
        return _deny(f"unknown_action:{action}")
    org, problem = check_user_and_org(db, user)
    if problem:
        return _deny(problem)
    if org is None:
        return _deny("no_org")
    acts = member_actions(db, user, org)
    if acts is None:
        return _deny("job_role_mismatch")

    if action == "pair":
        if org.tier not in ("admin", "reseller"):
            return _deny("pair_tier")
        return Decision("device" in acts, "ok" if "device" in acts else "job_role_denies")
    if action not in acts:
        return _deny("job_role_denies")

    if action == "members":
        if target_org_id is not None and target_org_id != org.id:
            return _deny("other_org")
        return Decision(True, "ok")
    if action == "billing":
        if org.tier == "admin" or target_org_id in (None, org.id):
            return Decision(True, "ok")
        return _deny("other_org")

    # grant：缺相機或目標組織一律拒絕（fail-closed），管理員也一樣
    if camera_id is None or target_org_id is None:
        return _deny("missing_target")
    target = db.get(Organization, target_org_id)
    if target is None or target.tier != "end_user":
        return _deny("target_not_end_user")
    if target.status != "active":
        return _deny("target_disabled")
    if org.tier == "admin":
        return Decision(True, "ok")
    if org.tier != "reseller":
        return _deny("grant_tier")
    if not _owned_by(db, camera_id, org.id):
        return _deny("not_owner")
    if not db.query(ResellerCustomer).filter_by(
            reseller_org_id=org.id, end_user_org_id=target_org_id).first():
        return _deny("not_customer")
    return Decision(True, "ok")


MANAGE_ORG_ACTIONS = ("members", "roles")


def can_manage(db: Session, user: Optional[User], action: str, target_org_id: int) -> Decision:
    """能不能管理 target_org 的成員（members）或職務（roles）（子專案 4A 決策 2、8）。

    平台：任何組織。二房東：自己；members 另含自己的客戶組織。客戶：只有自己。"""
    if action not in MANAGE_ORG_ACTIONS:
        return _deny(f"unknown_action:{action}")
    org, problem = check_user_and_org(db, user)
    if problem:
        return _deny(problem)
    if org is None:
        return _deny("no_org")
    acts = member_actions(db, user, org)
    if acts is None:
        return _deny("job_role_mismatch")
    if action not in acts:
        return _deny("job_role_denies")
    target = db.get(Organization, target_org_id)
    if target is None:
        return _deny("target_missing")
    if org.tier == "admin" or target.id == org.id:
        return Decision(True, "ok")
    if (action == "members" and org.tier == "reseller" and target.tier == "end_user"
            and db.query(ResellerCustomer).filter_by(
                reseller_org_id=org.id, end_user_org_id=target.id).first()):
        return Decision(True, "ok")
    return _deny("other_org")


def can_assign_role(db: Session, user: Optional[User], job_role: str, target_org_id: int) -> Decision:
    """能不能把 target_org 的某人指派成 job_role：要有 members 權限、職務層級相符、權限是自己的子集。"""
    d = can_org(db, user, "members", target_org_id=target_org_id)
    if not d.allowed:
        return d
    target = db.get(Organization, target_org_id)
    if target is None or JOB_ROLE_TIER.get(job_role) != target.tier:
        return _deny("role_tier_mismatch")
    mine = member_actions(db, user, _org_of(db, user)) or frozenset()
    if not role_actions(db, job_role) <= mine:
        return _deny("exceeds_own_actions")
    return Decision(True, "ok")
