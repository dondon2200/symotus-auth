"""子專案 4A：每個組織自己的職務。"""
import pytest

from models import InviteToken, JobRolePermission, Organization, OrgJobRole, User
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


from permissions.org_roles import (
    InvariantError, assign_member, create_role, delete_role, set_active, update_role,
)


def _manager_org(s, tier="reseller"):
    o = create_org(s, f"{tier}-org", tier)
    roles = org_roles.seed_org_roles(s, o)
    mgr_key = {"admin": "admin.sysadmin", "reseller": "reseller.manager", "end_user": "end_user.manager"}[tier]
    m = add_user(s, 500 + o.id, {"admin": "symotus_admin"}.get(tier, tier))
    assign_member(s, m, o, roles[mgr_key])
    return o, roles, m


def test_create_role_blank_and_copy(s):
    o, roles, _ = _manager_org(s)
    blank = create_role(s, o, "巡檢員")
    assert org_roles.actions_now(s, blank.id) == frozenset()
    copy = create_role(s, o, "安裝二組", copy_from=roles["reseller.installer"])
    assert org_roles.actions_now(s, copy.id) == org_roles.actions_now(s, roles["reseller.installer"].id)
    assert copy.template_key is None


def test_create_role_rejects_duplicate_and_bad_name(s):
    o, _, _ = _manager_org(s)
    with pytest.raises(InvariantError):
        create_role(s, o, "業務")
    with pytest.raises(InvariantError):
        create_role(s, o, "   ")
    with pytest.raises(InvariantError):
        create_role(s, o, "x" * 41)


def test_create_role_copy_from_other_org_rejected(s):
    o, _, _ = _manager_org(s)
    other = create_org(s, "別家", "reseller")
    with pytest.raises(InvariantError):
        create_role(s, o, "抄別家", copy_from=org_roles.seed_org_roles(s, other)["reseller.sales"])


def test_update_role_actions_and_tier_forbidden(s):
    o, roles, _ = _manager_org(s)
    update_role(s, roles["reseller.sales"], actions={"view", "stream"})
    assert org_roles.actions_now(s, roles["reseller.sales"].id) == {"view", "stream"}
    with pytest.raises(InvariantError, match="engineering"):
        update_role(s, roles["reseller.sales"], actions={"view", "engineering"})
    with pytest.raises(InvariantError):
        update_role(s, roles["reseller.sales"], actions={"bogus"})


def test_locked_sysadmin_role(s):
    o, roles, _ = _manager_org(s, "admin")
    with pytest.raises(InvariantError):
        update_role(s, roles["admin.sysadmin"], actions={"view"})
    with pytest.raises(InvariantError):
        delete_role(s, roles["admin.sysadmin"])
    update_role(s, roles["admin.sysadmin"], name="超級管理員")  # 改名可以


def test_cannot_remove_last_manager_actions(s):
    o, roles, _ = _manager_org(s, "end_user")  # 暫時防護 4A I1：二房東組織的管理員職務有成員時不能縮小，改用客戶組織
    with pytest.raises(InvariantError, match="成員管理"):
        update_role(s, roles["end_user.manager"], actions={"view"})


def test_delete_role_requires_move_to_when_members(s):
    o, roles, _ = _manager_org(s, "end_user")  # 暫時防護 4A I1：改用客戶組織（二房東組織不能放較小職務）
    u = add_user(s, 700, "end_user"); assign_member(s, u, o, roles["end_user.viewer"])
    with pytest.raises(InvariantError, match="1 位成員"):
        delete_role(s, roles["end_user.viewer"])
    moved = delete_role(s, roles["end_user.viewer"], move_to=roles["end_user.manager"])
    assert moved == 1 and s.get(User, 700).job_role_id == roles["end_user.manager"].id
    assert s.get(OrgJobRole, roles["end_user.viewer"].id) is None


def test_delete_role_revokes_pending_invites_without_move_to(s):
    o, roles, m = _manager_org(s)
    from datetime import datetime, timedelta
    inv = InviteToken(reseller_id=m.id, org_id=o.id, job_role_id=roles["reseller.sales"].id,
                      expires_at=datetime.utcnow() + timedelta(days=1))
    s.add(inv); s.flush()
    delete_role(s, roles["reseller.sales"])
    assert inv.status == "revoked"


def test_assign_member_sets_legacy_role_and_checks_org(s):
    o, roles, _ = _manager_org(s, "end_user")
    u = add_user(s, 800, "reseller", reseller_id=None)
    assign_member(s, u, o, roles["end_user.viewer"])
    assert (u.org_id, u.role, u.job_role) == (o.id, "end_user", "end_user.viewer")
    other = create_org(s, "別家", "end_user")
    with pytest.raises(InvariantError):
        assign_member(s, u, other, roles["end_user.viewer"])


def test_assign_member_away_cannot_leave_old_org_without_manager(s):
    o, roles, m = _manager_org(s)
    other, other_roles, _ = _manager_org(s, "end_user")
    with pytest.raises(InvariantError):
        assign_member(s, m, other, other_roles["end_user.viewer"])


def test_set_active_protects_last_manager(s):
    o, roles, m = _manager_org(s)
    with pytest.raises(InvariantError):
        set_active(s, m, False)
    u = add_user(s, 900, "reseller"); assign_member(s, u, o, roles["reseller.manager"])
    set_active(s, m, False)
    assert m.is_active is False
