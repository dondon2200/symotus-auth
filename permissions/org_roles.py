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
