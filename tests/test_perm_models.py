"""組織制權限的資料表（規格 §3）。"""
import pytest
from sqlalchemy.exc import IntegrityError

from models import Organization, CameraGrant, GuestGrant, PermissionDiff, OrgJobRole, OrgJobRoleAction
from tests.perm_helpers import make_factory, add_user


@pytest.fixture()
def s():
    session = make_factory()()
    yield session
    session.close()


def _org(s, name, tier):
    o = Organization(name=name, tier=tier, status="active")
    s.add(o); s.commit()
    return o


def test_user_has_org_columns(s):
    org = _org(s, "甲代理", "reseller")
    u = add_user(s, 1, "reseller")
    u.org_id, u.job_role = org.id, "reseller.manager"
    s.commit()
    assert s.get(type(u), 1).job_role == "reseller.manager"


def test_one_active_grant_per_camera_and_org(s):
    eu = _org(s, "客戶", "end_user")
    adm = _org(s, "Symotus", "admin")
    s.add(CameraGrant(camera_id=7, org_id=eu.id, granted_by_org_id=adm.id, level="full"))
    s.commit()
    s.add(CameraGrant(camera_id=7, org_id=eu.id, granted_by_org_id=adm.id, level="stream_only"))
    with pytest.raises(IntegrityError):
        s.commit()


def test_revoked_grant_does_not_block_new_one(s):
    from datetime import datetime
    eu = _org(s, "客戶", "end_user")
    adm = _org(s, "Symotus", "admin")
    s.add(CameraGrant(camera_id=7, org_id=eu.id, granted_by_org_id=adm.id, level="full",
                      revoked_at=datetime.utcnow()))
    s.add(CameraGrant(camera_id=7, org_id=eu.id, granted_by_org_id=adm.id, level="full"))
    s.commit()
    assert s.query(CameraGrant).count() == 2


def test_one_active_guest_grant_per_camera_and_user(s):
    u = add_user(s, 1)
    s.add(GuestGrant(camera_id=7, user_id=u.id, level="stream_only"))
    s.commit()
    s.add(GuestGrant(camera_id=7, user_id=u.id, level="photos_stream"))
    with pytest.raises(IntegrityError):
        s.commit()


def test_permission_diff_key_is_unique(s):
    row = dict(user_id=1, camera_id=7, action="view", legacy_result="deny", new_result="allow")
    s.add(PermissionDiff(**row, hits=1)); s.commit()
    s.add(PermissionDiff(**row, hits=1))
    with pytest.raises(IntegrityError):
        s.commit()


def test_second_admin_org_rejected(s):
    _org(s, "Symotus", "admin")
    with pytest.raises(IntegrityError):
        _org(s, "另一個", "admin")
    s.rollback()


def test_org_job_role_name_unique_per_org():
    s = make_factory()()
    a = Organization(name="A", tier="reseller"); b = Organization(name="B", tier="reseller")
    s.add_all([a, b]); s.flush()
    s.add_all([OrgJobRole(org_id=a.id, name="業務"), OrgJobRole(org_id=b.id, name="業務")])
    s.flush()  # 不同組織同名可以
    s.add(OrgJobRole(org_id=a.id, name="業務"))
    with pytest.raises(IntegrityError):
        s.flush()


def test_org_job_role_action_unique():
    s = make_factory()()
    o = Organization(name="A", tier="reseller"); s.add(o); s.flush()
    r = OrgJobRole(org_id=o.id, name="業務"); s.add(r); s.flush()
    s.add(OrgJobRoleAction(role_id=r.id, action="view")); s.flush()
    s.add(OrgJobRoleAction(role_id=r.id, action="view"))
    with pytest.raises(IntegrityError):
        s.flush()


def test_camera_grant_source_defaults_to_sync():
    s = make_factory()()
    a = Organization(name="P", tier="admin"); e = Organization(name="E", tier="end_user")
    s.add_all([a, e]); s.flush()
    g = CameraGrant(camera_id=1, org_id=e.id, granted_by_org_id=a.id, level="full")
    s.add(g); s.flush()
    assert g.source == "sync"
