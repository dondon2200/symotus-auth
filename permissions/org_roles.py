"""每個組織自己的職務（子專案 4A）：種子複製、回填、快取、增刪改、指派成員、不鎖死檢查。

寫入函式只 add／flush，不 commit（backfill_org_roles 例外，給 startup 用）；違反不變條件丟 InvariantError。
"""
import time
from typing import Optional

from sqlalchemy.orm import Session

from models import InviteToken, Organization, OrgJobRole, OrgJobRoleAction, User
from permissions.catalog import ALL_ACTIONS, JOB_ROLES, TIER_FORBIDDEN, TIER_LEGACY_ROLE, role_actions


class InvariantError(ValueError):
    """違反職務的不變條件（與 permissions.writes.InvariantError 同義，router 一起處理）。"""


MANAGE_ACTIONS = frozenset({"members", "roles"})
LOCKED_TEMPLATE = "admin.sysadmin"
NAME_MAX = 40

# ── 快取（60 秒；寫入後清掉） ─────────────────────────────────
_cache: dict = {"at": 0.0, "map": {}}
CACHE_TTL = 60


def invalidate_cache() -> None:
    _cache["at"] = 0.0


def actions_now(db: Session, role_id: int) -> frozenset:
    """直接查表，不經快取（寫入與不鎖死檢查用）。"""
    return frozenset(a for (a,) in db.query(OrgJobRoleAction.action)
                     .filter(OrgJobRoleAction.role_id == role_id).all())


def role_action_set(db: Session, role_id: int) -> frozenset:
    now = time.time()
    if now - _cache["at"] > CACHE_TTL:
        m: dict = {}
        for r in db.query(OrgJobRoleAction).all():
            m.setdefault(r.role_id, set()).add(r.action)
        _cache["map"] = {k: frozenset(v) for k, v in m.items()}
        _cache["at"] = now
    got = _cache["map"].get(role_id)
    if got is None:
        # 快取快照可能在 commit 前建立而缺新職務（含多 worker）：回頭直接查表並補進快取
        got = actions_now(db, role_id)
        if got:
            _cache["map"][role_id] = got
    return got


def _write_actions(db: Session, role: OrgJobRole, actions) -> None:
    db.query(OrgJobRoleAction).filter(OrgJobRoleAction.role_id == role.id).delete(synchronize_session=False)
    for a in sorted(actions):
        db.add(OrgJobRoleAction(role_id=role.id, action=a))
    db.flush()


# ── 種子與回填 ─────────────────────────────────────────────
def seed_org_roles(db: Session, org: Organization, by: Optional[int] = None) -> dict:
    """組織沒有任何職務時，依層級複製範本（勾選值取 job_role_permissions 目前的值）。"""
    existing = db.query(OrgJobRole).filter(OrgJobRole.org_id == org.id).order_by(OrgJobRole.id).all()
    if existing:
        return {r.template_key: r for r in existing if r.template_key}
    out = {}
    for key, tier, label, _acts in JOB_ROLES:
        if tier != org.tier:
            continue
        role = OrgJobRole(org_id=org.id, name=label, template_key=key, created_by=by, updated_by=by)
        db.add(role)
        db.flush()
        _write_actions(db, role, role_actions(db, key) - TIER_FORBIDDEN[org.tier])
        out[key] = role
    invalidate_cache()
    return out


def backfill_org_roles(db: Session) -> int:
    """每個組織補齊職務，並把只有 job_role 字串的成員補上 job_role_id。可重跑。"""
    n = 0
    for org in db.query(Organization).order_by(Organization.id).all():
        roles = seed_org_roles(db, org)
        for u in db.query(User).filter(User.org_id == org.id, User.job_role_id.is_(None),
                                       User.job_role.isnot(None)).all():
            r = roles.get(u.job_role)
            if r is not None:
                u.job_role_id = r.id
                n += 1
    db.commit()
    invalidate_cache()
    return n


# ── 查詢 ─────────────────────────────────────────────────
def is_locked(role: OrgJobRole) -> bool:
    return role.template_key == LOCKED_TEMPLATE


def member_count(db: Session, role_id: int) -> int:
    return db.query(User).filter(User.job_role_id == role_id).count()


def _org_of_role(db: Session, role: OrgJobRole) -> Organization:
    org = db.get(Organization, role.org_id)
    if org is None:
        raise InvariantError("職務所屬的組織不存在")
    return org


def _clean_name(db: Session, org_id: int, name: str, exclude_id: Optional[int] = None) -> str:
    name = (name or "").strip()
    if not name:
        raise InvariantError("職務名稱不能空白")
    if len(name) > NAME_MAX:
        raise InvariantError(f"職務名稱最多 {NAME_MAX} 個字")
    q = db.query(OrgJobRole).filter(OrgJobRole.org_id == org_id, OrgJobRole.name == name)
    if exclude_id is not None:
        q = q.filter(OrgJobRole.id != exclude_id)
    if q.first():
        raise InvariantError("同一個組織裡已經有同名的職務")
    return name


def _check_actions(org: Organization, actions) -> frozenset:
    actions = frozenset(actions)
    unknown = actions - frozenset(ALL_ACTIONS)
    if unknown:
        raise InvariantError(f"未知的動作：{', '.join(sorted(unknown))}")
    bad = actions & TIER_FORBIDDEN[org.tier]
    if bad:
        raise InvariantError(f"這個組織層級不能有：{', '.join(sorted(bad))}")
    return actions


# ── 暫時防護（子專案 4A I1）：舊閘門改走 engine 後移除 ─────────
def _tier_required_actions(org: Organization) -> Optional[frozenset]:
    """平台與二房東組織成員的職務至少要有的動作；客戶組織不限制（回 None）。"""
    if org.tier in ("admin", "reseller"):
        return frozenset(ALL_ACTIONS) - TIER_FORBIDDEN[org.tier]
    return None


def _assignable_msg() -> str:
    return "暫時只能指派具備完整管理權限的職務（舊系統權限尚未依職務區分）"


def is_assignable_tier_role(db: Session, org: Organization, role: OrgJobRole) -> bool:
    """暫時防護（子專案 4A I1）：這個職務能不能指派給該組織的成員（前端下拉用同一條規則）。"""
    required = _tier_required_actions(org)
    return required is None or required <= actions_now(db, role.id)


def assert_assignable_tier_role(db: Session, org: Organization, role: OrgJobRole) -> None:
    """暫時防護（子專案 4A I1）：舊閘門改走 engine 後移除。
    舊閘門與 Camera Backend token 只看 users.role（由組織層級決定），所以平台／二房東組織的成員
    若職務權限較少，仍會拿到整套舊權限。在舊閘門改走 engine 前，這兩種組織只能指派完整管理權限的職務。"""
    if not is_assignable_tier_role(db, org, role):
        raise InvariantError(_assignable_msg())


# ── 不鎖死 ──────────────────────────────────────────────
def assert_manager_kept(db: Session, org_id: Optional[int], *, allow_empty: bool = True) -> None:
    """組織還有成員（不論是否停用）時，至少一位「啟用中」成員的職務同時有 members 與 roles。"""
    if org_id is None:
        return
    members = db.query(User).filter(User.org_id == org_id).all()
    if not members and allow_empty:
        return
    for u in members:
        if u.is_active and u.job_role_id and MANAGE_ACTIONS <= actions_now(db, u.job_role_id):
            return
    raise InvariantError("組織至少要保留一位啟用中的成員，其職務同時有「成員管理」與「職務管理」")


# ── 寫入 ─────────────────────────────────────────────────
def create_role(db: Session, org: Organization, name: str, *, description: Optional[str] = None,
                copy_from: Optional[OrgJobRole] = None, by: Optional[int] = None) -> OrgJobRole:
    if copy_from is not None and copy_from.org_id != org.id:
        raise InvariantError("只能複製同一個組織的職務")
    role = OrgJobRole(org_id=org.id, name=_clean_name(db, org.id, name),
                      description=(description or "").strip() or None, created_by=by, updated_by=by)
    db.add(role)
    db.flush()
    if copy_from is not None:
        _write_actions(db, role, actions_now(db, copy_from.id) - TIER_FORBIDDEN[org.tier])
    invalidate_cache()
    return role


def update_role(db: Session, role: OrgJobRole, *, name: Optional[str] = None,
                description: Optional[str] = None, actions=None, by: Optional[int] = None) -> OrgJobRole:
    org = _org_of_role(db, role)
    if name is not None:
        role.name = _clean_name(db, org.id, name, exclude_id=role.id)
    if description is not None:
        role.description = description.strip() or None
    if actions is not None:
        new = _check_actions(org, actions)
        # 暫時防護（子專案 4A I1）：舊閘門改走 engine 後移除
        required = _tier_required_actions(org)
        if required is not None and not required <= new and member_count(db, role.id) > 0:
            raise InvariantError(_assignable_msg())
        if is_locked(role) and new != actions_now(db, role.id):
            raise InvariantError("系統管理員職務的權限固定全開，不能修改")
        _write_actions(db, role, new)
        assert_manager_kept(db, org.id)
    role.updated_by = by
    db.flush()
    invalidate_cache()
    return role


def delete_role(db: Session, role: OrgJobRole, *, move_to: Optional[OrgJobRole] = None,
                by: Optional[int] = None) -> int:
    if is_locked(role):
        raise InvariantError("系統管理員職務不能刪除")
    members = db.query(User).filter(User.job_role_id == role.id).all()
    if move_to is not None and (move_to.org_id != role.org_id or move_to.id == role.id):
        raise InvariantError("成員只能改用同一個組織的其他職務")
    if members and move_to is None:
        raise InvariantError(f"還有 {len(members)} 位成員使用這個職務，請先指定他們改用的職務")
    if members and move_to is not None:
        assert_assignable_tier_role(db, _org_of_role(db, role), move_to)  # 暫時防護（子專案 4A I1）：舊閘門改走 engine 後移除
    for u in members:
        u.job_role_id, u.job_role = move_to.id, move_to.template_key
    for inv in db.query(InviteToken).filter(InviteToken.job_role_id == role.id,
                                            InviteToken.status == "pending").all():
        if move_to is not None:
            inv.job_role_id = move_to.id
        else:
            inv.status = "revoked"
    db.query(OrgJobRoleAction).filter(OrgJobRoleAction.role_id == role.id).delete(synchronize_session=False)
    org_id = role.org_id
    db.delete(role)
    db.flush()
    assert_manager_kept(db, org_id)
    invalidate_cache()
    return len(members)


def assign_member(db: Session, user: User, org: Organization, role: OrgJobRole) -> None:
    """把帳號放進 org 並套用 role；同時讓舊欄位 users.role 與組織層級一致。"""
    if role.org_id != org.id:
        raise InvariantError("職務不屬於這個組織")
    assert_assignable_tier_role(db, org, role)  # 暫時防護（子專案 4A I1）：舊閘門改走 engine 後移除
    old_org_id = user.org_id
    user.org_id, user.job_role_id, user.job_role = org.id, role.id, role.template_key
    user.role = TIER_LEGACY_ROLE[org.tier]
    if org.tier != "end_user":
        user.reseller_id = None
    db.flush()
    if old_org_id and old_org_id != org.id:
        # 成員搬走後，舊組織不能沒人管（連清空也不行）
        assert_manager_kept(db, old_org_id, allow_empty=False)
    assert_manager_kept(db, org.id)


def set_active(db: Session, user: User, active: bool) -> None:
    user.is_active = bool(active)
    db.flush()
    if not active:
        assert_manager_kept(db, user.org_id)
