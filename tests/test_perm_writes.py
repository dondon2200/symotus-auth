"""寫入模組的不變條件（規格 §3.3）。"""
import pytest

from models import CameraGrant, ResellerCustomer
from permissions.writes import (
    InvariantError, create_org, get_or_create_admin_org, set_member, set_ownership,
    add_reseller_customer, grant_camera, revoke_grant, active_grant, grant_guest,
)
from tests.perm_helpers import make_factory, add_user


@pytest.fixture()
def s():
    session = make_factory()()
    yield session
    session.close()


@pytest.fixture()
def orgs(s):
    admin = get_or_create_admin_org(s)
    r1 = create_org(s, "甲代理", "reseller")
    r2 = create_org(s, "乙代理", "reseller")
    eu = create_org(s, "營造廠", "end_user")
    eu2 = create_org(s, "建設公司", "end_user")
    s.commit()
    return dict(admin=admin, r1=r1, r2=r2, eu=eu, eu2=eu2)


def test_only_one_admin_org(s, orgs):
    assert get_or_create_admin_org(s).id == orgs["admin"].id
    with pytest.raises(InvariantError):
        create_org(s, "另一個", "admin")


def test_unknown_tier_rejected(s):
    with pytest.raises(InvariantError):
        create_org(s, "x", "partner")


def test_job_role_must_match_org_tier(s, orgs):
    u = add_user(s, 1)
    with pytest.raises(InvariantError):
        set_member(s, u, orgs["eu"], "reseller.manager")
    set_member(s, u, orgs["eu"], "end_user.viewer")
    assert (u.org_id, u.job_role) == (orgs["eu"].id, "end_user.viewer")


def test_ownership_must_be_reseller_org(s, orgs):
    with pytest.raises(InvariantError):
        set_ownership(s, 7, orgs["eu"].id)
    assert set_ownership(s, 7, orgs["r1"].id) is True
    assert set_ownership(s, 7, orgs["r1"].id) is False  # 沒變更


def test_sync_does_not_override_manual_ownership(s, orgs):
    set_ownership(s, 7, orgs["r1"].id, source="manual")
    assert set_ownership(s, 7, orgs["r2"].id, source="sync") is False
    assert set_ownership(s, 7, orgs["r2"].id, source="manual") is True


def test_admin_can_grant_any_camera_to_end_user_org(s, orgs):
    g = grant_camera(s, 7, orgs["eu"].id, orgs["admin"].id, "full")
    assert g.level == "full" and active_grant(s, 7, orgs["eu"].id).id == g.id


def test_grant_target_must_be_end_user_org(s, orgs):
    with pytest.raises(InvariantError):
        grant_camera(s, 7, orgs["r2"].id, orgs["admin"].id, "full")


def test_reseller_can_grant_only_owned_camera_to_own_customer(s, orgs):
    set_ownership(s, 7, orgs["r1"].id)
    with pytest.raises(InvariantError):            # 不是自己的客戶
        grant_camera(s, 7, orgs["eu"].id, orgs["r1"].id, "full")
    add_reseller_customer(s, orgs["r1"].id, orgs["eu"].id)
    grant_camera(s, 7, orgs["eu"].id, orgs["r1"].id, "full")
    add_reseller_customer(s, orgs["r2"].id, orgs["eu"].id)
    with pytest.raises(InvariantError):            # 不是負責代理商（不允許二級代理）
        grant_camera(s, 7, orgs["eu"].id, orgs["r2"].id, "full")


def test_end_user_org_cannot_grant(s, orgs):
    with pytest.raises(InvariantError):
        grant_camera(s, 7, orgs["eu2"].id, orgs["eu"].id, "stream_only")


def test_regrant_updates_existing_active_row(s, orgs):
    grant_camera(s, 7, orgs["eu"].id, orgs["admin"].id, "full")
    grant_camera(s, 7, orgs["eu"].id, orgs["admin"].id, "stream_only")
    assert s.query(CameraGrant).count() == 1
    assert active_grant(s, 7, orgs["eu"].id).level == "stream_only"


def test_revoke_then_grant_creates_new_row(s, orgs):
    g = grant_camera(s, 7, orgs["eu"].id, orgs["admin"].id, "full")
    revoke_grant(s, g, "test")
    assert active_grant(s, 7, orgs["eu"].id) is None
    grant_camera(s, 7, orgs["eu"].id, orgs["admin"].id, "full")
    assert s.query(CameraGrant).count() == 2


def test_reseller_customer_tiers_and_idempotent(s, orgs):
    with pytest.raises(InvariantError):
        add_reseller_customer(s, orgs["eu"].id, orgs["eu2"].id)
    assert add_reseller_customer(s, orgs["r1"].id, orgs["eu"].id) is True
    assert add_reseller_customer(s, orgs["r1"].id, orgs["eu"].id) is False
    assert s.query(ResellerCustomer).count() == 1


def test_guest_grant_cannot_be_full(s):
    u = add_user(s, 1)
    with pytest.raises(InvariantError):
        grant_guest(s, 7, u.id, "full")
    assert grant_guest(s, 7, u.id, "photos_stream").level == "photos_stream"
