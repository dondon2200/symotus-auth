"""perm_gate：三種模式的行為（規格 §3）。"""
import pytest
from fastapi import HTTPException

import permissions.settings as ps
from models import PermissionDiff
from permissions.gate import perm_gate
from permissions.shadow import reset_throttle
from permissions.writes import create_org, set_member, set_ownership
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    ps.invalidate(); reset_throttle()
    s = factory()
    org = create_org(s, "甲代理", "reseller"); set_ownership(s, CAM, org.id)
    owner = add_user(s, 1, "reseller"); set_member(s, owner, org, "reseller.manager")
    stranger = add_user(s, 2, "reseller"); s.commit()
    yield dict(s=s, owner=owner, stranger=stranger)
    s.close(); ps.invalidate(); reset_throttle()


@pytest.mark.parametrize("mode", ["legacy", "shadow"])
def test_old_modes_run_legacy_block(env, mode):
    ps.set_engine_mode(env["s"], mode)
    ran = []
    with perm_gate(env["s"], env["stranger"], "view", CAM) as g:
        assert g.legacy is True
        ran.append(1)
    assert ran == [1]


def test_shadow_still_records_diff(env):
    ps.set_engine_mode(env["s"], "shadow")
    with pytest.raises(HTTPException):
        with perm_gate(env["s"], env["owner"], "settings", CAM, path="x") as g:
            if g.legacy:
                raise HTTPException(403, "舊規則拒絕")
    env["s"].expire_all()
    assert env["s"].query(PermissionDiff).count() == 1


def test_new_allows_and_skips_legacy(env):
    ps.set_engine_mode(env["s"], "new")
    with perm_gate(env["s"], env["owner"], "settings", CAM) as g:
        assert g.legacy is False


def test_new_denies_with_404_for_stranger(env):
    ps.set_engine_mode(env["s"], "new")
    with pytest.raises(HTTPException) as e:
        with perm_gate(env["s"], env["stranger"], "view", CAM):
            pytest.fail("區塊不該執行")
    assert e.value.status_code == 404


def test_new_records_no_diff(env):
    ps.set_engine_mode(env["s"], "new")
    with perm_gate(env["s"], env["owner"], "view", CAM):
        pass
    env["s"].expire_all()
    assert env["s"].query(PermissionDiff).count() == 0
