"""組織制權限的資料表（規格 §3）。"""
import pytest
from sqlalchemy.exc import IntegrityError

from models import Organization, CameraGrant, GuestGrant, PermissionDiff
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
