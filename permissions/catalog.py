"""組織制權限目錄：動作、預設職務範本、等級（規格 §2.2、§2.3、§4.1）。

JOB_ROLES 是「建組織時複製的預設範本」。每個組織實際的職務存在 org_job_roles（子專案 4A），
可以自行新增、刪除、改權限。job_role_permissions 只剩「範本目前的勾選值」用途（回填時讀取），
清理階段刪除。改這裡的預設值時，tests/test_perm_catalog.py 的 SPEC_TABLE 要一起改。
"""
import time
from typing import Optional

from sqlalchemy.orm import Session

from models import JobRolePermission

TIERS = ("admin", "reseller", "end_user")

CAMERA_ACTIONS = ("view", "stream", "download", "timelapse", "settings", "control",
                  "device", "link", "engineering")
ORG_ACTIONS = ("grant", "members", "roles", "billing")
ALL_ACTIONS = CAMERA_ACTIONS + ORG_ACTIONS

_ALL = frozenset(ALL_ACTIONS)
_WATCH = frozenset({"view", "stream", "download", "timelapse"})

# (職務代號, 組織層級, 中文名稱, 預設允許的動作)。順序＝管理頁顯示順序。
JOB_ROLES = [
    ("admin.sysadmin",     "admin",    "系統管理員", _ALL),
    ("admin.sales",        "admin",    "業務",       _WATCH | {"link", "grant", "billing"}),
    ("admin.maintenance",  "admin",    "技術維護",   _WATCH | {"settings", "control", "device", "engineering"}),
    ("admin.developer",    "admin",    "開發人員",   _WATCH | {"settings", "control", "device", "engineering"}),
    ("reseller.manager",   "reseller", "管理員",     _ALL - {"engineering"}),
    ("reseller.sales",     "reseller", "業務",       _WATCH | {"link", "grant", "billing"}),
    ("reseller.installer", "reseller", "技術安裝",   frozenset({"view", "stream", "settings", "control", "device"})),
    ("end_user.manager",   "end_user", "管理員",     _WATCH | {"settings", "control", "link", "members", "roles", "billing"}),
    ("end_user.viewer",    "end_user", "唯讀",       frozenset({"view", "stream"})),
]
JOB_ROLE_TIER = {key: tier for key, tier, _label, _acts in JOB_ROLES}
JOB_ROLE_LABEL = {key: label for key, _tier, label, _acts in JOB_ROLES}
_DEFAULT_ACTIONS = {key: frozenset(acts) for key, _tier, _label, acts in JOB_ROLES}
DEFAULT_ROLE_FOR_TIER = {"admin": "admin.sysadmin", "reseller": "reseller.manager", "end_user": "end_user.manager"}

# 各組織層級不能擁有的動作（職務勾選時直接擋下；判斷時也會再扣掉一次）
TIER_FORBIDDEN = {
    "admin": frozenset(),
    "reseller": frozenset({"engineering"}),
    "end_user": frozenset({"engineering", "device", "grant"}),
}
# 組織層級 → 舊的 users.role（舊閘門與同步仍讀這個欄位，兩者必須一致）
TIER_LEGACY_ROLE = {"admin": "symotus_admin", "reseller": "reseller", "end_user": "end_user"}

LEVEL_ORDER = {"stream_only": 0, "photos_stream": 1, "full": 2}
LEVEL_ACTIONS = {
    "stream_only": frozenset({"view"}),
    "photos_stream": frozenset({"view", "stream", "download", "timelapse", "link"}),
    "full": frozenset({"view", "stream", "download", "timelapse", "link", "settings", "control"}),
}
GUEST_ACTIONS = frozenset({"view", "stream", "download"})
GUEST_MAX_LEVEL = "photos_stream"


def cap_level(level: str, ceiling: str) -> str:
    """level 與 ceiling 取較低者。"""
    return level if LEVEL_ORDER[level] <= LEVEL_ORDER[ceiling] else ceiling


def seed_job_role_permissions(db: Session) -> None:
    """補齊缺少的列（不覆寫既有 allowed）。main.py startup 呼叫。"""
    existing = {(r.job_role, r.action) for r in db.query(JobRolePermission).all()}
    dirty = False
    for key, tier, _label, allowed in JOB_ROLES:
        for action in ALL_ACTIONS:
            if (key, action) not in existing:
                db.add(JobRolePermission(tier=tier, job_role=key, action=action, allowed=action in allowed))
                dirty = True
    if dirty:
        db.commit()
        invalidate_role_actions_cache()


# ── 60 秒 in-memory cache ─────────────────────────────────────
_cache: dict = {"at": 0.0, "map": {}}
CACHE_TTL = 60


def role_actions(db: Session, job_role: Optional[str]) -> frozenset:
    """職務允許的動作。表內缺列退回目錄預設；目錄沒有的職務回空集合（fail-closed）。"""
    if job_role not in _DEFAULT_ACTIONS:
        return frozenset()
    now = time.time()
    if now - _cache["at"] > CACHE_TTL:
        rows: dict = {}
        for r in db.query(JobRolePermission).all():
            rows.setdefault(r.job_role, {})[r.action] = bool(r.allowed)
        _cache["map"], _cache["at"] = rows, now
    stored = _cache["map"].get(job_role, {})
    default = _DEFAULT_ACTIONS[job_role]
    return frozenset(a for a in ALL_ACTIONS if stored.get(a, a in default))


def invalidate_role_actions_cache() -> None:
    _cache["at"] = 0.0
