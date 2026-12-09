"""角色政策功能鍵 → 新規則對應（規格 §7.3，S7）。"""
import pytest

import permissions.settings as ps
from permissions.role_keys import ROLE_KEYS, role_key_allows
from permissions.writes import add_reseller_customer, create_org, grant_camera, set_member, set_ownership
from role_policies import CATALOGUE, role_allows
from tests.perm_helpers import add_user, make_factory


@pytest.fixture()
def s(monkeypatch):
    factory = make_factory(); monkeypatch.setattr(ps, "session_factory", factory); ps.invalidate()
    s = factory(); yield s; s.close(); ps.invalidate()


def _member(s, tier, job_role, uid=1, role="end_user"):
    org = create_org(s, f"{tier}-org", tier)
    u = add_user(s, uid, role); set_member(s, u, org, job_role); s.commit()
    return u


def test_keys_match_catalogue():
    assert set(ROLE_KEYS) == set(CATALOGUE) and len(ROLE_KEYS) == 12


def test_installer_can_create_camera_but_not_invite(s):
    u = _member(s, "reseller", "reseller.installer", role="reseller")
    assert role_key_allows(s, "camera.create", u)
    assert not role_key_allows(s, "account.invite", u)


@pytest.mark.parametrize("key", ["account.invite_reseller", "invitation.revoke_any"])
def test_admin_only_keys(s, key):
    r = _member(s, "reseller", "reseller.manager", uid=1, role="reseller")
    assert not role_key_allows(s, key, r)
    a = _member(s, "admin", "admin.sysadmin", uid=2, role="symotus_admin")
    assert role_key_allows(s, key, a)


def test_action_keys_follow_job_role(s):
    mgr = _member(s, "reseller", "reseller.manager", uid=1, role="reseller")
    inst = _member(s, "reseller", "reseller.installer", uid=2, role="reseller")
    assert role_key_allows(s, "account.invite", mgr)
    assert role_key_allows(s, "account.grant_access", mgr)
    assert role_key_allows(s, "camera.delete.own", inst)       # installer 有 device
    assert not role_key_allows(s, "camera.share.own", inst)    # installer 沒有 link
    assert not role_key_allows(s, "account.create", inst)      # 沒有 members
    assert not role_key_allows(s, "support.grant", inst)
    assert role_key_allows(s, "account.create", mgr)
    assert role_key_allows(s, "support.grant", mgr)


def test_jobs_view_all_admin_org_or_flag(s):
    r = _member(s, "reseller", "reseller.manager", uid=1, role="reseller")
    assert not role_key_allows(s, "jobs.view_all", r)
    r.jobs_view_all = True; s.commit()
    assert role_key_allows(s, "jobs.view_all", r)
    a = _member(s, "admin", "admin.sysadmin", uid=2, role="end_user")
    assert role_key_allows(s, "jobs.view_all", a)              # admin 組織成員，角色不是 symotus_admin


def test_project_create_needs_settings_on_some_camera(s):
    rs = create_org(s, "甲代理", "reseller"); set_ownership(s, 7, rs.id)
    eu = create_org(s, "營造廠", "end_user")
    add_reseller_customer(s, rs.id, eu.id)
    viewer = add_user(s, 1); set_member(s, viewer, eu, "end_user.viewer")
    mgr = add_user(s, 2); set_member(s, mgr, eu, "end_user.manager")
    grant_camera(s, 7, eu.id, rs.id, "full"); s.commit()
    for k in ("project.create", "project.delete"):
        assert role_key_allows(s, k, mgr)
        assert not role_key_allows(s, k, viewer)
    a = _member(s, "admin", "admin.sysadmin", uid=3, role="symotus_admin")
    assert role_key_allows(s, "project.create", a)


def test_inactive_or_no_org_denied(s):
    u = add_user(s, 1, "reseller")
    assert not role_key_allows(s, "camera.create", u)


def test_role_allows_switches_by_mode(s):
    u = _member(s, "reseller", "reseller.installer", role="reseller")
    assert role_allows(s, "account.invite", u)            # legacy：reseller 預設允許
    ps.set_engine_mode(s, "new")
    assert not role_allows(s, "account.invite", u)        # new：installer 沒有 members
    assert role_allows(s, "camera.create", u)


def test_jobs_can_view_all_follows_new_mode(s):
    from routers.jobs import _can_view_all
    a = _member(s, "admin", "admin.sysadmin", uid=2, role="end_user")
    r = _member(s, "reseller", "reseller.manager", uid=3, role="reseller")
    ps.set_engine_mode(s, "new")
    assert _can_view_all(a, s)
    assert not _can_view_all(r, s)


def test_require_feature_admin_not_allowed_still_403_in_new_mode(s):
    from fastapi import HTTPException
    a = _member(s, "admin", "admin.sysadmin", uid=5, role="symotus_admin")
    ps.set_engine_mode(s, "new")
    import inspect
    from role_policies import require_feature
    checker = require_feature("account.create", admin_allowed=False)
    # 直接呼叫依賴函式：admin 一律 403，不論模式
    with pytest.raises(HTTPException) as e:
        checker(current_user=a, db=s)
    assert e.value.status_code == 403
