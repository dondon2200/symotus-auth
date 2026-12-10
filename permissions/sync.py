"""從舊資料（users／camera_access／camera_invitations）同步到組織制的表（規格 §5）。

可重複執行：第一次是搬遷，之後在 shadow／new 模式期間每小時跑一次，讓新表跟上新帳號、新配對、
新增或撤銷的授權；camera_access 有變動的 commit 也會經 permissions.autosync 在背景觸發（子專案 3，S6）。
子專案 4 清理舊表、新表成為唯一寫入來源之後，這個同步才停用。

判斷不出來的情況不自動決定，列進 conflicts，由人工用 overrides 指定歸屬。
"""
import asyncio
import logging
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from database import SessionLocal
from models import (CameraAccess, CameraGrant, CameraInvitation, CameraOwnership, GuestGrant,
                    Organization, User)
from permissions.catalog import GUEST_MAX_LEVEL, LEVEL_ORDER, cap_level
from permissions.writes import (
    add_reseller_customer, create_org, get_or_create_admin_org, grant_camera, grant_guest,
    revoke_grant, revoke_guest, set_member, set_ownership,
)

logger = logging.getLogger(__name__)

CONFLICT_KINDS = {
    "multiple_owners": "同一台相機有兩個以上 reseller 自我授權",
    "unknown_owner": "相機沒有 reseller 自我授權，卻有 reseller 發出的授權",
    "end_user_self_grant": "end_user 有自我授權列（新架構沒有對應）",
    "end_user_reshare": "end_user 直接授權給別人（新架構不允許）",
    "granter_not_owner": "reseller 授權了不是自己負責的相機",
    "reseller_holds_foreign_camera": "reseller 持有別人授予的相機（新架構不允許）",
    "override_unknown_user": "人工指定的負責代理商帳號不存在或不是 reseller",
    "role_org_mismatch": "帳號角色與所屬組織層級不一致",
    "unknown_level": "授權等級不是已知的三種",
    "sync_in_progress": "另一個同步正在執行",
}

# 任意常數，專屬於這支同步，用來擋住併發執行（PostgreSQL advisory lock）
SYNC_ADVISORY_LOCK_KEY = 7302401


@dataclass
class Conflict:
    kind: str
    camera_id: Optional[int]
    user_id: Optional[int]
    detail: str


@dataclass
class SyncReport:
    orgs_created: int = 0
    members_set: int = 0
    ownership_changed: int = 0
    customers_added: int = 0
    grants_added: int = 0
    grants_updated: int = 0
    grants_revoked: int = 0
    guests_added: int = 0
    guests_updated: int = 0
    guests_revoked: int = 0
    invitations_tagged: int = 0
    conflicts: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


_ROLE_TIER = {"symotus_admin": "admin", "reseller": "reseller", "end_user": "end_user"}


def _is_link(a: CameraAccess) -> bool:
    return a.invitation_id not in (None, 0)


def _keep_higher(want: dict, key, value) -> None:
    """value[0] 是等級；同一個 key 有多筆來源時保留等級較高的。"""
    cur = want.get(key)
    if cur is None or LEVEL_ORDER[value[0]] > LEVEL_ORDER[cur[0]]:
        want[key] = value


def reconcile(db: Session, *, dry_run: bool = False,
              overrides: Optional[dict] = None) -> SyncReport:
    report = SyncReport()
    try:
        _reconcile(db, report, overrides or {})
        if dry_run:
            db.rollback()
        else:
            db.commit()
    except Exception:
        db.rollback()
        raise
    if _skipped_by_lock(report):
        logger.debug("權限同步略過：另一個同步正在執行")
        return report
    logger.info(
        "權限同步完成（dry_run=%s）：組織 +%d、成員 %d、歸屬 %d、客戶 +%d、授權 +%d/~%d/-%d、訪客 +%d/~%d/-%d、連結標記 %d、衝突 %d",
        dry_run, report.orgs_created, report.members_set, report.ownership_changed, report.customers_added,
        report.grants_added, report.grants_updated, report.grants_revoked,
        report.guests_added, report.guests_updated, report.guests_revoked,
        report.invitations_tagged, len(report.conflicts))
    return report


def _skipped_by_lock(report: SyncReport) -> bool:
    """這次是否因為另一個同步持有 advisory lock 而整個略過（不是真的衝突）。"""
    return any(c.kind == "sync_in_progress" for c in report.conflicts)


def _try_sync_lock(db: Session) -> bool:
    """取得交易層級 advisory lock（commit／rollback 時自動釋放）。SQLite 沒有，直接視為取得。"""
    if db.get_bind().dialect.name != "postgresql":
        return True
    return bool(db.execute(text("SELECT pg_try_advisory_xact_lock(:k)"),
                           {"k": SYNC_ADVISORY_LOCK_KEY}).scalar())


def _reconcile(db: Session, r: SyncReport, overrides: dict) -> None:
    if not _try_sync_lock(db):
        r.conflicts.append(Conflict("sync_in_progress", None, None, "另一個同步正在執行，本次略過"))
        return
    had_admin = db.query(Organization).filter(Organization.tier == "admin").first() is not None
    admin_org = get_or_create_admin_org(db)
    if not had_admin:
        r.orgs_created += 1
    users = {u.id: u for u in db.query(User).order_by(User.id).all()}
    accesses = db.query(CameraAccess).order_by(CameraAccess.id).all()
    by_user = defaultdict(list)
    for a in accesses:
        by_user[a.user_id].append(a)

    # 1. 帳號 → 組織（已有 org_id 的不動，人工合併後的結果會保留）
    for u in sorted(users.values(), key=lambda x: x.id):
        if u.org_id:
            continue
        if u.role == "symotus_admin":
            set_member(db, u, admin_org, "admin.sysadmin")
        elif u.role == "reseller":
            org = create_org(db, u.full_name or u.username, "reseller")
            r.orgs_created += 1
            set_member(db, u, org, "reseller.manager")
        elif u.role == "end_user":
            direct = [a for a in by_user[u.id] if not _is_link(a)]
            if u.reseller_id is None and not direct:
                continue  # 只靠連結取得相機（或什麼都沒有）→ 訪客
            org = create_org(db, u.full_name or u.username, "end_user")
            r.orgs_created += 1
            set_member(db, u, org, "end_user.manager")
        else:
            continue
        r.members_set += 1

    # 1b. 角色與組織層級不一致的帳號（管理員改過角色卻沒動 org_id）：回報並整個略過
    tier_of = {o.id: o.tier for o in db.query(Organization).all()}
    mismatched = set()
    for u in users.values():
        if not u.org_id:
            continue
        tier = tier_of.get(u.org_id)
        if tier != _ROLE_TIER.get(u.role):
            mismatched.add(u.id)
            r.conflicts.append(Conflict("role_org_mismatch", None, u.id,
                                        f"{u.username} role={u.role} org_tier={tier}"))

    # 2. 相機歸屬
    frozen_cams = {a.camera_id for a in accesses
                   if a.granted_by == a.user_id and a.user_id in mismatched}
    frozen_cams |= {a.camera_id for a in accesses
                    if a.granted_by != a.user_id and a.granted_by in mismatched}
    candidates = defaultdict(set)
    for a in accesses:
        if a.granted_by != a.user_id:
            continue
        u = users.get(a.user_id)
        if u is None or u.id in mismatched:
            continue
        if u.role == "reseller":
            candidates[a.camera_id].add(u.org_id)
        elif u.role == "end_user":
            r.conflicts.append(Conflict("end_user_self_grant", a.camera_id, u.id,
                                        f"{u.username} 自我授權 {a.permission_level}"))

    by_username = {u.username: u for u in users.values()}
    for cam, uname in overrides.items():
        if uname is None:
            org_id = None
        else:
            ou = by_username.get(uname)
            if ou is None or ou.role != "reseller" or not ou.org_id:
                r.conflicts.append(Conflict("override_unknown_user", cam, None, f"找不到 reseller 帳號 {uname}"))
                continue
            if ou.id in mismatched:
                r.conflicts.append(Conflict("override_unknown_user", cam, ou.id,
                                            f"帳號 {uname} 角色與組織層級不符（role/org mismatch），暫不指定"))
                continue
            org_id = ou.org_id
        if set_ownership(db, cam, org_id, source="manual"):
            r.ownership_changed += 1

    reseller_granted = {a.camera_id for a in accesses if a.granted_by != a.user_id
                        and a.granted_by not in mismatched
                        and getattr(users.get(a.granted_by), "role", None) == "reseller"}
    manual = {o.camera_id for o in db.query(CameraOwnership).all() if o.source == "manual"}
    for cam in sorted({a.camera_id for a in accesses}):
        if cam in overrides or cam in manual or cam in frozen_cams:
            continue
        orgs = candidates.get(cam, set())
        if len(orgs) > 1:
            names = ", ".join(sorted(u.username for u in users.values()
                                     if u.role == "reseller" and u.org_id in orgs))
            r.conflicts.append(Conflict("multiple_owners", cam, None, names))
            continue
        if len(orgs) == 1:
            target = next(iter(orgs))
        elif cam in reseller_granted:
            r.conflicts.append(Conflict("unknown_owner", cam, None, "沒有任何 reseller 自我授權"))
            continue
        else:
            target = None  # admin 直營
        if set_ownership(db, cam, target, source="sync"):
            r.ownership_changed += 1
    owner_of = {o.camera_id: o.reseller_org_id for o in db.query(CameraOwnership).all()}

    # 3. 期望的授權
    want_grants: dict = {}     # (camera_id, org_id) -> (level, granter_org_id)
    want_guests: dict = {}     # (camera_id, user_id) -> (level, invitation_id)
    want_customers: set = set()
    frozen_grants: set = set()   # (camera_id, org_id)：涉及不符帳號，不新增也不撤銷
    frozen_guests: set = set()   # (camera_id, user_id)
    # 子專案 4A：被組織授權 API 動過的（相機, 組織）由 API 全權管理，同步不新增、不更新、不撤銷，
    # 也不因這些舊列補回客戶關係（否則 API 撤銷授權並移除客戶關係後，下一輪同步又會加回來）
    manual_keys = {(g.camera_id, g.org_id) for g in
                   db.query(CameraGrant).filter(CameraGrant.source == "manual").all()}
    for a in accesses:
        if a.granted_by == a.user_id:
            # end_user 自配對的舊列：新架構沒有對應，改由 admin 組織授權同等級，讓可見相機不變（§9）
            u = users.get(a.user_id)
            if u is not None and u.id in mismatched and u.org_id:
                frozen_grants.add((a.camera_id, u.org_id))
            if (u is not None and u.role == "end_user" and u.id not in mismatched and u.org_id
                    and not _is_link(a) and a.permission_level in LEVEL_ORDER
                    and a.camera_id in owner_of and owner_of[a.camera_id] is None):
                _keep_higher(want_grants, (a.camera_id, u.org_id), (a.permission_level, admin_org.id))
            continue
        u, g = users.get(a.user_id), users.get(a.granted_by)
        if u is None or g is None or u.role == "symotus_admin":
            continue
        if u.id in mismatched or g.id in mismatched:
            if u.org_id:
                frozen_grants.add((a.camera_id, u.org_id))
            frozen_guests.add((a.camera_id, u.id))
            continue
        if a.permission_level not in LEVEL_ORDER:
            r.conflicts.append(Conflict("unknown_level", a.camera_id, a.user_id, a.permission_level))
            continue
        if _is_link(a) or u.org_id is None:
            level = cap_level(a.permission_level, GUEST_MAX_LEVEL)
            _keep_higher(want_guests, (a.camera_id, u.id), (level, a.invitation_id if _is_link(a) else None))
            continue
        if u.role == "reseller":
            if owner_of.get(a.camera_id) == u.org_id:
                continue  # 這家就是負責代理商（例如人工指定），歸屬已涵蓋，舊列不必轉換
            r.conflicts.append(Conflict("reseller_holds_foreign_camera", a.camera_id, u.id,
                                        f"{u.username} 由 {g.username} 授予 {a.permission_level}"))
            continue
        if g.role == "symotus_admin":
            granter_org = admin_org.id
        elif g.role == "reseller":
            if a.camera_id not in owner_of or owner_of[a.camera_id] != g.org_id:
                r.conflicts.append(Conflict("granter_not_owner", a.camera_id, u.id, f"{g.username} → {u.username}"))
                continue
            granter_org = g.org_id
            if (a.camera_id, u.org_id) not in manual_keys:
                want_customers.add((g.org_id, u.org_id))
        else:
            r.conflicts.append(Conflict("end_user_reshare", a.camera_id, u.id, f"{g.username} → {u.username}"))
            continue
        _keep_higher(want_grants, (a.camera_id, u.org_id), (a.permission_level, granter_org))

    # reseller_id 指向的代理商也算客戶關係（沒有任何授權時也要有）
    for u in users.values():
        if u.role != "end_user" or u.id in mismatched or not u.org_id or u.reseller_id is None:
            continue
        rs = users.get(u.reseller_id)
        if rs is not None and rs.role == "reseller" and rs.id not in mismatched and rs.org_id:
            want_customers.add((rs.org_id, u.org_id))

    # 4. 套用（客戶關係要先於授權，grant_camera 會檢查）
    for reseller_org, eu_org in sorted(want_customers):
        if add_reseller_customer(db, reseller_org, eu_org):
            r.customers_added += 1

    active = {(g.camera_id, g.org_id): g for g in
              db.query(CameraGrant).filter(CameraGrant.revoked_at.is_(None)).all()}
    for (cam, org_id), (level, granter_org) in sorted(want_grants.items()):
        if (cam, org_id) in manual_keys:
            continue
        cur = active.get((cam, org_id))
        if cur is None:
            grant_camera(db, cam, org_id, granter_org, level)
            r.grants_added += 1
        elif (cam, org_id) in frozen_grants:
            continue
        elif cur.level != level or cur.granted_by_org_id != granter_org:
            grant_camera(db, cam, org_id, granter_org, level)
            r.grants_updated += 1
    for key, cur in active.items():
        if key in manual_keys:
            continue
        if key not in want_grants and key not in frozen_grants:
            revoke_grant(db, cur, "legacy_removed")
            r.grants_revoked += 1

    active_guests = {(g.camera_id, g.user_id): g for g in
                     db.query(GuestGrant).filter(GuestGrant.revoked_at.is_(None)).all()}
    for (cam, user_id), (level, inv_id) in sorted(want_guests.items()):
        cur = active_guests.get((cam, user_id))
        if cur is None:
            grant_guest(db, cam, user_id, level, inv_id)
            r.guests_added += 1
        elif (cam, user_id) in frozen_guests:
            continue
        elif cur.level != level or cur.invitation_id != inv_id:
            grant_guest(db, cam, user_id, level, inv_id)
            r.guests_updated += 1
    for key, cur in active_guests.items():
        if key not in want_guests and key not in frozen_guests:
            revoke_guest(db, cur, "legacy_removed")
            r.guests_revoked += 1

    # 5. 分享連結標上所屬組織
    for inv in db.query(CameraInvitation).filter(CameraInvitation.org_id.is_(None)).all():
        u = users.get(inv.inviter_id)
        if u is not None and u.org_id:
            inv.org_id = u.org_id
            r.invitations_tagged += 1
    db.flush()


SYNC_INTERVAL_SECONDS = 3600

# 每小時同步會跑一段較長的交易，不能用 permissions.settings.session_factory：
# 那是只給影子比對與模式讀取用的 2 連線小池（逾時 0.5 秒），同步佔住會餓死正在服務的請求。
# 這裡改用主連線池；測試時以 monkeypatch 換成測試用 factory。
sync_session_factory = SessionLocal


def sync_once() -> Optional[SyncReport]:
    """shadow／new 模式才同步（實作調整 4；子專案 3 S6：new 模式持續同步，直到子專案 4 清理舊表）。

    legacy 模式等人工跑過搬遷腳本、確認報表後才開始。
    除了每小時迴圈與手動 POST，camera_access 有變動的 commit 也會經 permissions.autosync 觸發。
    """
    from permissions import settings as perm_settings
    if perm_settings.get_engine_mode() not in ("shadow", "new"):
        return None
    with sync_session_factory() as db:
        db.info["perm_sync"] = True  # 標記為同步自己的 session，autosync 不會因它的 commit 再觸發
        report = reconcile(db)
    if report.conflicts and not _skipped_by_lock(report):
        logger.warning("permission sync：%d 筆衝突待人工處理", len(report.conflicts))
    return report


async def start_permission_sync_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(sync_once)
        except Exception:
            logger.exception("permission sync 失敗")
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)
