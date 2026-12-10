"""子專案 4A：每個組織自己的職務。"""
import pytest

from models import JobRolePermission, Organization, OrgJobRole, User
from permissions import org_roles
from permissions.catalog import JOB_ROLES, invalidate_role_actions_cache, role_actions, seed_job_role_permissions
from permissions.engine import member_actions
from permissions.writes import create_org, set_member
from tests.perm_helpers import add_user, make_factory


@pytest.fixture()
def s():
    invalidate_role_actions_cache(); org_roles.invalidate_cache()
    session = make_factory()()
    seed_job_role_permissions(session)
    yield session
    session.close()
    invalidate_role_actions_cache(); org_roles.invalidate_cache()


def _org(s, tier, name=None):
    o = Organization(name=name or tier, tier=tier, status="active")
    s.add(o); s.flush()
    return o


def test_seed_copies_templates_of_tier(s):
    o = _org(s, "reseller")
    roles = org_roles.seed_org_roles(s, o)
    assert set(roles) == {"reseller.manager", "reseller.sales", "reseller.installer"}
    assert roles["reseller.manager"].name == "管理員"
    assert org_roles.actions_now(s, roles["reseller.installer"].id) == role_actions(s, "reseller.installer")


def test_seed_uses_current_tweaked_values(s):
    row = s.query(JobRolePermission).filter_by(job_role="reseller.sales", action="settings").one()
    row.allowed = True; s.commit(); invalidate_role_actions_cache()
    roles = org_roles.seed_org_roles(s, _org(s, "reseller"))
    assert "settings" in org_roles.actions_now(s, roles["reseller.sales"].id)


def test_seed_is_idempotent(s):
    o = _org(s, "end_user")
    first = org_roles.seed_org_roles(s, o)
    second = org_roles.seed_org_roles(s, o)
    assert {k: r.id for k, r in first.items()} == {k: r.id for k, r in second.items()}
    assert s.query(OrgJobRole).filter_by(org_id=o.id).count() == 2


def test_orgs_get_independent_copies(s):
    a, b = _org(s, "reseller", "A"), _org(s, "reseller", "B")
    ra, rb = org_roles.seed_org_roles(s, a), org_roles.seed_org_roles(s, b)
    assert ra["reseller.sales"].id != rb["reseller.sales"].id


def test_create_org_seeds_roles(s):
    o = create_org(s, "新代理商", "reseller")
    assert s.query(OrgJobRole).filter_by(org_id=o.id).count() == 3


def test_set_member_writes_job_role_id(s):
    o = create_org(s, "客戶", "end_user")
    u = add_user(s, 10, "end_user")
    set_member(s, u, o, "end_user.viewer")
    role = s.get(OrgJobRole, u.job_role_id)
    assert role.org_id == o.id and role.template_key == "end_user.viewer"


def test_backfill_sets_job_role_id_for_legacy_members(s):
    o = _org(s, "reseller")
    u = add_user(s, 11, "reseller"); u.org_id, u.job_role = o.id, "reseller.installer"; s.commit()
    assert org_roles.backfill_org_roles(s) == 1
    assert s.get(OrgJobRole, s.get(User, 11).job_role_id).template_key == "reseller.installer"
    assert org_roles.backfill_org_roles(s) == 0  # 可重跑


def test_member_actions_equal_before_and_after_backfill(s):
    """上線前後判斷結果必須完全相同。"""
    users = []
    uid = 100
    for key, tier, _label, _acts in JOB_ROLES:
        o = _org(s, tier, f"{tier}-{uid}") if tier != "admin" or not s.query(Organization).filter_by(tier="admin").first() \
            else s.query(Organization).filter_by(tier="admin").first()
        u = add_user(s, uid, {"admin": "symotus_admin"}.get(tier, tier))
        u.org_id, u.job_role = o.id, key; s.commit()
        users.append((u, o)); uid += 1
    before = {u.id: member_actions(s, u, o) for u, o in users}
    org_roles.backfill_org_roles(s)
    after = {u.id: member_actions(s, s.get(User, u.id), o) for u, o in users}
    assert before == after


def test_member_actions_rejects_role_of_other_org(s):
    a, b = _org(s, "reseller", "A"), _org(s, "reseller", "B")
    rb = org_roles.seed_org_roles(s, b)
    u = add_user(s, 12, "reseller"); u.org_id, u.job_role_id = a.id, rb["reseller.manager"].id; s.commit()
    assert member_actions(s, u, a) is None


def test_role_action_set_falls_back_when_cache_snapshot_lacks_role(s):
    """快取在 seed 之後、commit 之前被重建時會缺新職務；查不到要回頭直接查表。"""
    import time
    o = create_org(s, "新代理商", "reseller")
    s.commit()
    role = s.query(OrgJobRole).filter_by(org_id=o.id).first()
    expected = org_roles.actions_now(s, role.id)
    assert expected
    org_roles._cache["map"] = {}
    org_roles._cache["at"] = time.time()
    assert org_roles.role_action_set(s, role.id) == expected
    assert org_roles._cache["map"][role.id] == expected
