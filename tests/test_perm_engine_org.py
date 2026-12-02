"""can_org() 與 can_assign_role()（規格 §4.3）。"""
import pytest

from permissions.catalog import invalidate_role_actions_cache
from permissions.engine import can_org, can_assign_role
from permissions.writes import (
    create_org, get_or_create_admin_org, set_member, set_ownership, add_reseller_customer,
)
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def w():
    invalidate_role_actions_cache(); invalidate_lock_cache()
    s = make_factory()()
    admin = get_or_create_admin_org(s)
    r1 = create_org(s, "甲代理", "reseller")
    r2 = create_org(s, "乙代理", "reseller")
    eu = create_org(s, "營造廠", "end_user")
    eu2 = create_org(s, "建設公司", "end_user")
    set_ownership(s, CAM, r1.id)
    add_reseller_customer(s, r1.id, eu.id)
    s.commit()
    role = {"admin": "symotus_admin", "reseller": "reseller", "end_user": "end_user"}

    def person(id, org, job_role):
        u = add_user(s, id, role[org.tier])
        set_member(s, u, org, job_role); s.commit()
        return u
    yield dict(s=s, admin=admin, r1=r1, r2=r2, eu=eu, eu2=eu2, person=person)
    s.close()
    invalidate_role_actions_cache()


def test_pair_needs_device_and_reseller_or_admin(w):
    assert can_org(w["s"], w["person"](1, w["r1"], "reseller.installer"), "pair").allowed
    assert not can_org(w["s"], w["person"](2, w["r1"], "reseller.sales"), "pair").allowed
    assert can_org(w["s"], w["person"](3, w["admin"], "admin.maintenance"), "pair").allowed
    assert can_org(w["s"], w["person"](4, w["eu"], "end_user.manager"), "pair").reason == "pair_tier"


def test_guest_has_no_org_actions(w):
    guest = add_user(w["s"], 9)
    assert can_org(w["s"], guest, "billing").reason == "no_org"


def test_members_only_own_org(w):
    mgr = w["person"](1, w["eu"], "end_user.manager")
    assert can_org(w["s"], mgr, "members", target_org_id=w["eu"].id).allowed
    assert can_org(w["s"], mgr, "members", target_org_id=w["eu2"].id).reason == "other_org"
    viewer = w["person"](2, w["eu"], "end_user.viewer")
    assert can_org(w["s"], viewer, "members", target_org_id=w["eu"].id).reason == "job_role_denies"


def test_billing_own_org_or_admin_all(w):
    mgr = w["person"](1, w["r1"], "reseller.manager")
    assert can_org(w["s"], mgr, "billing", target_org_id=w["r1"].id).allowed
    assert not can_org(w["s"], mgr, "billing", target_org_id=w["r2"].id).allowed
    sales = w["person"](2, w["admin"], "admin.sales")
    assert can_org(w["s"], sales, "billing", target_org_id=w["r2"].id).allowed


def test_reseller_grant_only_owned_camera_to_own_customer(w):
    sales = w["person"](1, w["r1"], "reseller.sales")
    assert can_org(w["s"], sales, "grant", camera_id=CAM, target_org_id=w["eu"].id).allowed
    assert can_org(w["s"], sales, "grant", camera_id=CAM, target_org_id=w["eu2"].id).reason == "not_customer"
    assert can_org(w["s"], sales, "grant", camera_id=99, target_org_id=w["eu"].id).reason == "not_owner"
    other = w["person"](2, w["r2"], "reseller.manager")
    assert not can_org(w["s"], other, "grant", camera_id=CAM, target_org_id=w["eu"].id).allowed


def test_admin_grant_any_camera_but_target_must_be_end_user(w):
    sales = w["person"](1, w["admin"], "admin.sales")
    assert can_org(w["s"], sales, "grant", camera_id=99, target_org_id=w["eu2"].id).allowed
    assert can_org(w["s"], sales, "grant", camera_id=99, target_org_id=w["r2"].id).reason == "target_not_end_user"


def test_end_user_cannot_grant(w):
    mgr = w["person"](1, w["eu"], "end_user.manager")
    assert not can_org(w["s"], mgr, "grant", camera_id=CAM, target_org_id=w["eu2"].id).allowed


def test_assign_role_must_be_subset_and_same_tier(w):
    eu_mgr = w["person"](1, w["eu"], "end_user.manager")
    assert can_assign_role(w["s"], eu_mgr, "end_user.viewer", w["eu"].id).allowed
    assert can_assign_role(w["s"], eu_mgr, "end_user.manager", w["eu"].id).allowed
    assert can_assign_role(w["s"], eu_mgr, "reseller.manager", w["eu"].id).reason == "role_tier_mismatch"
    r_mgr = w["person"](2, w["r1"], "reseller.manager")
    assert can_assign_role(w["s"], r_mgr, "reseller.installer", w["r1"].id).allowed
    sales = w["person"](3, w["r1"], "reseller.sales")
    assert can_assign_role(w["s"], sales, "reseller.sales", w["r1"].id).reason == "job_role_denies"


def test_assign_role_cannot_exceed_own_actions(w):
    from models import JobRolePermission
    # 把 reseller.manager 的 settings 拿掉，管理員就不能指派有 settings 的 installer
    w["s"].query(JobRolePermission).filter_by(job_role="reseller.manager", action="settings").delete()
    w["s"].add(JobRolePermission(tier="reseller", job_role="reseller.manager", action="settings", allowed=False))
    w["s"].commit(); invalidate_role_actions_cache()
    mgr = w["person"](1, w["r1"], "reseller.manager")
    assert can_assign_role(w["s"], mgr, "reseller.installer", w["r1"].id).reason == "exceeds_own_actions"


def test_grant_requires_camera_and_target(w):
    # 缺任一參數一律拒絕（fail-closed），不論角色是經銷或管理員
    sales = w["person"](1, w["r1"], "reseller.sales")
    assert can_org(w["s"], sales, "grant", camera_id=CAM).reason == "missing_target"
    assert can_org(w["s"], sales, "grant", target_org_id=w["eu"].id).reason == "missing_target"
    adm = w["person"](2, w["admin"], "admin.sales")
    assert can_org(w["s"], adm, "grant", target_org_id=w["eu"].id).reason == "missing_target"


def test_grant_to_disabled_customer_denied(w):
    w["eu"].status = "disabled"
    w["s"].commit()
    sales = w["person"](1, w["r1"], "reseller.sales")
    assert can_org(w["s"], sales, "grant", camera_id=CAM, target_org_id=w["eu"].id).reason == "target_disabled"
