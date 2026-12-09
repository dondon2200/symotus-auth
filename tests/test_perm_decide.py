"""decide()／raise_for()：子專案 3 的判斷與錯誤碼（規格 §3.1）。"""
import pytest
from fastapi import HTTPException

import permissions.settings as ps
from permissions.decide import decide, raise_for
from permissions.engine import Decision
from permissions.writes import add_reseller_customer, create_org, set_member, set_ownership
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def s(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    ps.invalidate()
    s = factory()
    yield s
    s.close(); ps.invalidate()


def test_set_mode_accepts_new(s):
    ps.set_engine_mode(s, "new")
    assert ps.get_engine_mode() == "new"


def test_camera_action_uses_can(s):
    org = create_org(s, "甲代理", "reseller"); set_ownership(s, CAM, org.id)
    u = add_user(s, 1, "reseller"); set_member(s, u, org, "reseller.manager"); s.commit()
    assert decide(s, u, "settings", CAM).allowed


def test_grant_uses_can_org_with_camera(s):
    org = create_org(s, "甲代理", "reseller"); set_ownership(s, CAM, org.id)
    eu = create_org(s, "營造廠", "end_user"); add_reseller_customer(s, org.id, eu.id)
    u = add_user(s, 1, "reseller"); set_member(s, u, org, "reseller.manager"); s.commit()
    assert decide(s, u, "grant", CAM, target_org_id=eu.id).allowed


@pytest.mark.parametrize("reason,status", [
    ("no_relation", 404), ("camera_locked", 403), ("job_role_denies", 403), ("user_inactive", 403)])
def test_raise_for_status(reason, status):
    with pytest.raises(HTTPException) as e:
        raise_for(Decision(False, reason), CAM)
    assert e.value.status_code == status
    if reason == "camera_locked":
        assert e.value.detail["code"] == "CAMERA_LOCKED"


def test_raise_for_org_action_never_404():
    with pytest.raises(HTTPException) as e:
        raise_for(Decision(False, "no_relation"), None)
    assert e.value.status_code == 403
