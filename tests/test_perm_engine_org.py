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
    from models import OrgJobRoleAction
    from permissions import org_roles
    # 把甲代理「管理員」職務（組織自己的副本）的 settings 拿掉，管理員就不能指派有 settings 的 installer
    mgr = w["person"](1, w["r1"], "reseller.manager")
    w["s"].query(OrgJobRoleAction).filter_by(role_id=mgr.job_role_id, action="settings").delete()
    w["s"].commit(); org_roles.invalidate_cache()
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


# ---- can_manage（子專案 4A）----
from permissions.engine import can_manage
from permissions.org_roles import invalidate_cache as _inv_roles
from permissions.writes import add_reseller_customer as _add_rc, create_org as _create_org
from tests.perm_helpers import add_org_member


def _env():
    _inv_roles()
    s = make_factory()()
    from permissions.catalog import seed_job_role_permissions, invalidate_role_actions_cache as _ir
    _ir(); seed_job_role_permissions(s)
    plat = _create_org(s, "Symotus", "admin")
    rs = _create_org(s, "代理商", "reseller")
    eu = _create_org(s, "客戶", "end_user")
    other = _create_org(s, "別家客戶", "end_user")
    _add_rc(s, rs.id, eu.id); s.commit()
    return s, plat, rs, eu, other


def test_platform_manages_any_org():
    s, plat, rs, eu, other = _env()
    admin = add_org_member(s, 1, plat, "admin.sysadmin")
    for org in (plat, rs, eu, other):
        assert can_manage(s, admin, "roles", org.id).allowed
        assert can_manage(s, admin, "members", org.id).allowed


def test_platform_sales_without_members_denied():
    s, plat, rs, *_ = _env()
    sales = add_org_member(s, 2, plat, "admin.sales")
    assert can_manage(s, sales, "members", rs.id).reason == "job_role_denies"


def test_reseller_roles_only_own_org():
    s, plat, rs, eu, other = _env()
    m = add_org_member(s, 3, rs, "reseller.manager")
    assert can_manage(s, m, "roles", rs.id).allowed
    assert can_manage(s, m, "roles", eu.id).reason == "other_org"


def test_reseller_members_own_and_customers():
    s, plat, rs, eu, other = _env()
    m = add_org_member(s, 4, rs, "reseller.manager")
    assert can_manage(s, m, "members", rs.id).allowed
    assert can_manage(s, m, "members", eu.id).allowed
    assert can_manage(s, m, "members", other.id).reason == "other_org"
    assert can_manage(s, m, "members", plat.id).reason == "other_org"


def test_end_user_manager_own_org_only():
    s, plat, rs, eu, other = _env()
    m = add_org_member(s, 5, eu, "end_user.manager")
    assert can_manage(s, m, "roles", eu.id).allowed
    assert can_manage(s, m, "members", other.id).reason == "other_org"
    viewer = add_org_member(s, 6, eu, "end_user.viewer")
    assert can_manage(s, viewer, "members", eu.id).reason == "job_role_denies"


def test_missing_target_and_unknown_action():
    s, plat, *_ = _env()
    admin = add_org_member(s, 7, plat, "admin.sysadmin")
    assert can_manage(s, admin, "roles", 9999).reason == "target_missing"
    assert not can_manage(s, admin, "billing", plat.id).allowed
