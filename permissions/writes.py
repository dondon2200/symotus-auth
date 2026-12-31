"""組織制權限的寫入：組織、歸屬、授權表的唯一寫入入口（規格 §3.3）。

router 與腳本不直接寫這幾張表。函式只 add／flush，不 commit，交易邊界由呼叫端決定。
違反不變條件丟 InvariantError。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from models import (CameraAccess, CameraGrant, CameraNotifyPref, CameraOwnership, CameraServiceHold, GuestGrant,
                    Organization, ResellerCustomer, User)
from permissions.catalog import (DEFAULT_ROLE_FOR_TIER, GUEST_MAX_LEVEL, JOB_ROLE_TIER, LEVEL_ORDER, TIERS, cap_level)

ADMIN_ORG_NAME = "Symotus"


class InvariantError(ValueError):
    """違反組織制權限的不變條件。"""


def _org(db: Session, org_id: int) -> Organization:
    org = db.get(Organization, org_id)
    if org is None:
        raise InvariantError(f"組織 {org_id} 不存在")
    return org


def create_org(db: Session, name: str, tier: str, created_by: Optional[int] = None) -> Organization:
    if tier not in TIERS:
        raise InvariantError(f"未知的組織層級：{tier}")
    if tier == "admin" and db.query(Organization).filter(Organization.tier == "admin").order_by(Organization.id).first():
        raise InvariantError("admin 組織只能有一個")
    org = Organization(name=name, tier=tier, status="active", created_by=created_by)
    db.add(org)
    db.flush()
    from permissions.org_roles import seed_org_roles  # 避免循環匯入
    seed_org_roles(db, org, by=created_by)
    return org


def get_or_create_admin_org(db: Session) -> Organization:
    org = db.query(Organization).filter(Organization.tier == "admin").order_by(Organization.id).first()
    return org or create_org(db, ADMIN_ORG_NAME, "admin")


def set_member(db: Session, user: User, org: Organization, job_role: str) -> None:
    """依範本代號放進組織（同步與腳本用）。新程式請用 org_roles.assign_member。"""
    if JOB_ROLE_TIER.get(job_role) != org.tier:
        raise InvariantError(f"職務 {job_role} 不屬於 {org.tier} 組織")
    from permissions.org_roles import seed_org_roles
    role = seed_org_roles(db, org).get(job_role)
    if role is None:
        raise InvariantError(f"組織 {org.name} 沒有由 {job_role} 複製的職務")
    user.org_id, user.job_role, user.job_role_id = org.id, job_role, role.id
    db.flush()


def set_ownership(db: Session, camera_id: int, reseller_org_id: Optional[int], *,
                  source: str = "sync", by: Optional[int] = None) -> bool:
    """設定相機的負責代理商（None = admin 直營）。source="sync" 不覆寫 manual 列。回傳是否有變更。"""
    if reseller_org_id is not None and _org(db, reseller_org_id).tier != "reseller":
        raise InvariantError("相機的負責單位只能是 reseller 組織（或 NULL = admin 直營）")
    row = db.get(CameraOwnership, camera_id)
    if row is None:
        db.add(CameraOwnership(camera_id=camera_id, reseller_org_id=reseller_org_id,
                               source=source, updated_by=by))
        db.flush()
        return True
    if row.source == "manual" and source != "manual":
        return False
    if row.reseller_org_id == reseller_org_id and row.source == source:
        return False
    row.reseller_org_id, row.source, row.updated_by = reseller_org_id, source, by
    db.flush()
    return True


def add_reseller_customer(db: Session, reseller_org_id: int, end_user_org_id: int,
                          created_by: Optional[int] = None) -> bool:
    if _org(db, reseller_org_id).tier != "reseller" or _org(db, end_user_org_id).tier != "end_user":
        raise InvariantError("客戶關係只能是 reseller 組織 → end_user 組織")
    exists = db.query(ResellerCustomer).filter_by(
        reseller_org_id=reseller_org_id, end_user_org_id=end_user_org_id).first()
    if exists:
        return False
    db.add(ResellerCustomer(reseller_org_id=reseller_org_id, end_user_org_id=end_user_org_id,
                            created_by=created_by))
    db.flush()
    return True


def active_grant(db: Session, camera_id: int, org_id: int) -> Optional[CameraGrant]:
    return db.query(CameraGrant).filter(
        CameraGrant.camera_id == camera_id, CameraGrant.org_id == org_id,
        CameraGrant.revoked_at.is_(None)).first()


def grant_camera(db: Session, camera_id: int, org_id: int, granted_by_org_id: int, level: str,
                 created_by: Optional[int] = None, source: str = "sync") -> CameraGrant:
    """跨組織授權；已有有效授權就更新等級與授權來源。source：sync（切換前由舊表產生）｜manual（API）。"""
    if source not in ("sync", "manual"):
        raise InvariantError(f"未知的授權來源：{source}")
    if level not in LEVEL_ORDER:
        raise InvariantError(f"未知的授權等級：{level}")
    target = _org(db, org_id)
    if target.tier != "end_user":
        raise InvariantError("跨組織授權的對象只能是 end_user 組織")
    granter = _org(db, granted_by_org_id)
    if granter.tier == "reseller":
        own = db.get(CameraOwnership, camera_id)
        if own is None or own.reseller_org_id != granter.id:
            raise InvariantError("只有相機的負責代理商可以授權（不允許二級代理）")
        if not db.query(ResellerCustomer).filter_by(
                reseller_org_id=granter.id, end_user_org_id=target.id).first():
            raise InvariantError("授權對象不在此代理商的客戶清單")
    elif granter.tier != "admin":
        raise InvariantError("end_user 組織不能授權給其他組織")
    g = active_grant(db, camera_id, org_id)
    if g is not None:
        g.level, g.granted_by_org_id = level, granter.id
        if source == "manual":  # 同步不把 manual 改回 sync
            g.source = "manual"
        db.flush()
        return g
    g = CameraGrant(camera_id=camera_id, org_id=org_id, granted_by_org_id=granter.id,
                    level=level, created_by=created_by, source=source)
    db.add(g)
    db.flush()
    return g


def revoke_grant(db: Session, grant: CameraGrant, reason: str) -> None:
    grant.revoked_at, grant.revoke_reason = datetime.utcnow(), reason
    db.flush()


def active_guest_grant(db: Session, camera_id: int, user_id: int) -> Optional[GuestGrant]:
    return db.query(GuestGrant).filter(
        GuestGrant.camera_id == camera_id, GuestGrant.user_id == user_id,
        GuestGrant.revoked_at.is_(None)).first()


def grant_guest(db: Session, camera_id: int, user_id: int, level: str,
                invitation_id: Optional[int] = None) -> GuestGrant:
    if level not in LEVEL_ORDER or LEVEL_ORDER[level] > LEVEL_ORDER[GUEST_MAX_LEVEL]:
        raise InvariantError("訪客授權最高到「縮時與下載」")
    if db.get(User, user_id) is None:
        raise InvariantError(f"帳號 {user_id} 不存在")
    gg = active_guest_grant(db, camera_id, user_id)
    if gg is not None:
        gg.level, gg.invitation_id = level, invitation_id
        db.flush()
        return gg
    gg = GuestGrant(camera_id=camera_id, user_id=user_id, level=level, invitation_id=invitation_id)
    db.add(gg)
    db.flush()
    return gg


def revoke_guest(db: Session, guest_grant: GuestGrant, reason: str) -> None:
    guest_grant.revoked_at, guest_grant.revoke_reason = datetime.utcnow(), reason
    db.flush()


def ensure_org(db: Session, user: User) -> None:
    """確保帳號有所屬組織，並補上二房東的客戶關係。建帳、改角色、改所屬二房東之後都要呼叫。

    平台與二房東帳號一定有組織。end_user 有上層（reseller_id）才有自己的組織；
    只靠分享連結取得相機的人是訪客，不建組織。"""
    if user.org_id is None:
        # 鎖住帳號再看一次：同一人的兩個請求同時走到這裡，會各建一個組織。
        # 只重讀組織欄位，呼叫端還沒寫入的變更（例如剛設定的 reseller_id）要保留。
        locked = db.query(User.org_id).filter(User.id == user.id).with_for_update().scalar()
        if locked is not None:
            db.refresh(user, ["org_id", "job_role", "job_role_id"])
    if user.org_id is None:
        if user.role == "symotus_admin":
            org = get_or_create_admin_org(db)
        elif user.role == "reseller" or (user.role == "end_user" and user.reseller_id is not None):
            org = create_org(db, user.full_name or user.username, user.role, created_by=user.created_by)
        else:
            return
        set_member(db, user, org, DEFAULT_ROLE_FOR_TIER[org.tier])
    if user.role != "end_user" or user.reseller_id is None or _org(db, user.org_id).tier != "end_user":
        return
    upper = db.get(User, user.reseller_id)
    if upper is not None and upper.org_id and _org(db, upper.org_id).tier == "reseller":
        add_reseller_customer(db, upper.org_id, user.org_id, created_by=upper.id)


def grant_to_user(db: Session, camera_id: int, user: User, level: str, by: User) -> str:
    """把相機給某個帳號（核准存取請求、帳號邀請夾帶相機），回傳實際生效的等級。

    有客戶組織的人 → 授權給他的組織；沒有組織的人 → 訪客授權（最高到縮時與下載）。
    平台成員與負責這台相機的二房東本來就有權限，不寫任何列。
    呼叫端要先確認 by 有資格授權；這裡只守資料的不變條件。"""
    from services.notify_prefs import default_on
    org = _org(db, user.org_id) if user.org_id else None
    if org is not None and org.tier != "end_user":
        own = db.get(CameraOwnership, camera_id)
        if org.tier == "admin" or (own is not None and own.reseller_org_id == org.id):
            return "full"
        raise InvariantError("相機不能授權給其他二房東；要換負責單位請由平台調整相機歸屬")
    if org is None:
        level = cap_level(level, GUEST_MAX_LEVEL)
        grant_guest(db, camera_id, user.id, level)
    else:
        if not by.org_id:
            raise InvariantError("授權人不屬於任何組織")
        grant_camera(db, camera_id, org.id, by.org_id, level, created_by=by.id, source="manual")
    default_on(db, user.id, camera_id)
    return level


def transfer_ownership(db: Session, camera_id: int, reseller_org_id: Optional[int], by: Optional[int]) -> int:
    """更換負責單位（None = admin 直營），並撤銷舊負責單位發出的授權；回傳撤銷幾筆。

    授權方只能是平台或目前的負責二房東；不撤銷的話，舊二房東的客戶會繼續看得到相機。"""
    set_ownership(db, camera_id, reseller_org_id, source="manual", by=by)
    keep = {get_or_create_admin_org(db).id, reseller_org_id}
    revoked = 0
    for g in db.query(CameraGrant).filter(CameraGrant.camera_id == camera_id,
                                          CameraGrant.revoked_at.is_(None)).all():
        if g.granted_by_org_id not in keep:
            revoke_grant(db, g, "ownership_changed")
            revoked += 1
    return revoked


def purge_camera(db: Session, camera_id: int, reason: str = "camera_deleted") -> dict:
    """相機已從 Camera Backend 刪除：清掉 auth 這邊所有指向它的權限資料，回傳各表動到的筆數。

    歸屬列、通知開關與已退場的 camera_access 直接刪；組織授權與訪客授權改成已撤銷，保留紀錄。重複呼叫不會出錯。"""
    out = {"camera_id": camera_id, "ownership": 0, "grants": 0, "guests": 0, "accesses": 0}
    out["ownership"] = db.query(CameraOwnership).filter(CameraOwnership.camera_id == camera_id).delete()
    for g in db.query(CameraGrant).filter(CameraGrant.camera_id == camera_id,
                                          CameraGrant.revoked_at.is_(None)).all():
        revoke_grant(db, g, reason)
        out["grants"] += 1
    for gg in db.query(GuestGrant).filter(GuestGrant.camera_id == camera_id,
                                          GuestGrant.revoked_at.is_(None)).all():
        revoke_guest(db, gg, reason)
        out["guests"] += 1
    db.query(CameraNotifyPref).filter(CameraNotifyPref.camera_id == camera_id).delete()
    db.query(CameraServiceHold).filter(CameraServiceHold.camera_id == camera_id).delete()   # 相機已不在，不必再補送
    out["accesses"] = db.query(CameraAccess).filter(CameraAccess.camera_id == camera_id).delete()
    return out
