"""組織制權限測試共用：SQLite in-memory（StaticPool，讓多個 session 共用同一個資料庫）。

每個連線各自一份的預設 in-memory 資料庫不能跨 session／執行緒共用，所以用 StaticPool。
"""
from sqlalchemy import ARRAY, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from models import (
    Base, User, CameraAccess, CameraInvitation, AuditLog, FeaturePolicy, RolePolicy,
    Organization, JobRolePermission, CameraOwnership, CameraGrant, GuestGrant,
    ResellerCustomer, PermissionDiff, PermissionSetting, CameraNotifyPref, CameraServiceHold,
    BillingPlanV2, BillingSubscriptionV2, BillingBill, OrgJobRole, OrgJobRoleAction, InviteToken, RefreshToken,
)


@compiles(ARRAY, "sqlite")
def _array_as_json_for_sqlite(element, compiler, **kw):  # pragma: no cover - DDL only
    return "JSON"


PERM_TABLES = [
    User.__table__, CameraAccess.__table__, CameraInvitation.__table__, AuditLog.__table__,
    FeaturePolicy.__table__, RolePolicy.__table__,
    Organization.__table__, OrgJobRole.__table__, OrgJobRoleAction.__table__, JobRolePermission.__table__, CameraOwnership.__table__,
    CameraGrant.__table__, GuestGrant.__table__, ResellerCustomer.__table__,
    PermissionDiff.__table__, PermissionSetting.__table__, CameraNotifyPref.__table__, CameraServiceHold.__table__,
    # 鎖機判斷（services.billing_v2.locked_camera_ids）會查這幾張
    BillingPlanV2.__table__, BillingSubscriptionV2.__table__, BillingBill.__table__,
    InviteToken.__table__, RefreshToken.__table__,
]


def make_factory() -> sessionmaker:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=PERM_TABLES)
    return sessionmaker(bind=engine)


def add_user(s, id, role="end_user", **kw) -> User:
    u = User(id=id, username=kw.pop("username", f"u{id}"), email=kw.pop("email", f"u{id}@x.com"),
             role=role, is_active=kw.pop("is_active", True), **kw)
    s.add(u); s.commit()
    return u


def add_access(s, camera_id, user, granted_by, level="full", invitation_id=0) -> CameraAccess:
    """寫一列已退場的 camera_access。只有退場轉換（permissions.sync／retire）的測試該用。"""
    a = CameraAccess(camera_id=camera_id, user_id=user.id, granted_by=granted_by,
                     permission_level=level, invitation_id=invitation_id)
    s.add(a); s.commit()
    return a


def add_org_member(s, user_id, org, template_key, role=None, **kw) -> User:
    """建帳號並放進 org、套用該組織由 template_key 複製出來的職務（Task 3 之後可用）。"""
    from permissions.catalog import TIER_LEGACY_ROLE
    from permissions.org_roles import seed_org_roles
    roles = seed_org_roles(s, org)
    u = add_user(s, user_id, role or TIER_LEGACY_ROLE[org.tier], **kw)
    u.org_id, u.job_role, u.job_role_id = org.id, template_key, roles[template_key].id
    s.commit()
    return u


def own_camera(s, camera_id, user) -> None:
    """讓二房東帳號負責這台相機（沒有組織就先建）。"""
    from permissions.writes import ensure_org, set_ownership
    ensure_org(s, user)
    set_ownership(s, camera_id, user.org_id, source="manual")
    s.commit()


def guest_camera(s, camera_id, user, level="photos_stream", invitation_id=None) -> None:
    """訪客授權（分享連結）。"""
    from permissions.writes import grant_guest
    grant_guest(s, camera_id, user.id, level, invitation_id)
    s.commit()


def customer_camera(s, camera_id, user, level="full", reseller=None) -> None:
    """授權給 user 所屬的客戶組織；沒有組織就先建，職務是管理員。reseller=None 由平台授權。"""
    from permissions.catalog import DEFAULT_ROLE_FOR_TIER
    from permissions.writes import (add_reseller_customer, create_org, get_or_create_admin_org, grant_camera,
                                    set_member)
    if user.org_id is None:
        set_member(s, user, create_org(s, f"{user.username} 的公司", "end_user"), DEFAULT_ROLE_FOR_TIER["end_user"])
    if reseller is None:
        by = get_or_create_admin_org(s).id
    else:
        by = reseller.org_id
        add_reseller_customer(s, by, user.org_id)
    grant_camera(s, camera_id, user.org_id, by, level, source="manual")
    s.commit()


def join_platform(s, user) -> None:
    """放進平台組織（系統管理員職務）。"""
    from permissions.writes import ensure_org
    ensure_org(s, user)
    s.commit()
