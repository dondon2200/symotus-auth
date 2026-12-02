"""組織制權限測試共用：SQLite in-memory（StaticPool，讓多個 session 共用同一個資料庫）。

影子比對會另開 session 寫差異，所以不能用每個連線各自一份的預設 in-memory 資料庫。
"""
from sqlalchemy import ARRAY, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from models import (
    Base, User, CameraAccess, CameraInvitation, AuditLog, FeaturePolicy, RolePolicy,
    Organization, JobRolePermission, CameraOwnership, CameraGrant, GuestGrant,
    ResellerCustomer, PermissionDiff, PermissionSetting,
    BillingPlanV2, BillingSubscriptionV2, BillingBill,
)


@compiles(ARRAY, "sqlite")
def _array_as_json_for_sqlite(element, compiler, **kw):  # pragma: no cover - DDL only
    return "JSON"


PERM_TABLES = [
    User.__table__, CameraAccess.__table__, CameraInvitation.__table__, AuditLog.__table__,
    FeaturePolicy.__table__, RolePolicy.__table__,
    Organization.__table__, JobRolePermission.__table__, CameraOwnership.__table__,
    CameraGrant.__table__, GuestGrant.__table__, ResellerCustomer.__table__,
    PermissionDiff.__table__, PermissionSetting.__table__,
    # 鎖機判斷（services.billing_v2.locked_camera_ids）會查這幾張
    BillingPlanV2.__table__, BillingSubscriptionV2.__table__, BillingBill.__table__,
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
    a = CameraAccess(camera_id=camera_id, user_id=user.id, granted_by=granted_by,
                     permission_level=level, invitation_id=invitation_id)
    s.add(a); s.commit()
    return a
