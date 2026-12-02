"""6 個閘門都掛上影子比對，且舊規則的結果不變（規格 §6、§9）。

每題都造「舊規則拒絕、新規則放行」的情境（新表故意和舊表不一致），
確認：例外照舊丟出、差異有記錄。舊規則放行的路徑會打 Camera Backend，不在這裡測。
"""
import asyncio

import pytest
from fastapi import HTTPException

import permissions.settings as ps
import routers.cameras as cameras_mod
from models import PermissionDiff, RolePolicy
from permissions.actions import action_for_proxy, feature_to_action
from permissions.catalog import invalidate_role_actions_cache
from permissions.shadow import reset_throttle
from permissions.writes import (
    add_reseller_customer, create_org, grant_camera, grant_guest, set_member, set_ownership,
)
from policies import invalidate_cache
from role_policies import invalidate_role_cache
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user, add_access

CAM = 7


class FakeRequest:
    def __init__(self, method="POST"):
        self.method = method
        self.headers = {}
        self.query_params = {}

    async def body(self):
        return b"{}"

    async def json(self):
        return {}


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    for f in (ps.invalidate, reset_throttle, invalidate_role_actions_cache, invalidate_lock_cache,
              invalidate_cache, invalidate_role_cache):
        f()

    async def no_token(*a, **k):
        return None
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", no_token)
    s = factory()
    ps.set_engine_mode(s, "shadow")
    org = create_org(s, "甲代理", "reseller")
    eu_org = create_org(s, "營造廠", "end_user")
    set_ownership(s, CAM, org.id)
    add_reseller_customer(s, org.id, eu_org.id)
    s.commit()
    yield dict(s=s, org=org, eu_org=eu_org)
    s.close()
    ps.invalidate(); reset_throttle(); invalidate_cache(); invalidate_role_cache()


def _only_diff(s):
    s.expire_all()
    [d] = s.query(PermissionDiff).all()
    return d


def test_action_mapping():
    assert action_for_proxy("GET", "timesnap") == "view"
    assert action_for_proxy("GET", "timelapse-jobs") == "download"
    assert action_for_proxy("PUT", "timesnap") == "settings"
    assert action_for_proxy("PUT", "") == "settings"           # 改名
    assert action_for_proxy("POST", "ptz/left") == "control"
    assert action_for_proxy("POST", "replace-device") == "device"
    assert action_for_proxy("POST", "timelapse-jobs") == "timelapse"
    assert feature_to_action("photos.download") == "download"


def test_get_camera(env):
    s = env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "stream_only"); s.commit()       # 新：訪客可看；舊：沒有 camera_access
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.get_camera(CAM, current_user=guest, db=s))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("view", "deny", "allow")


def test_proxy_write(env):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    eu = add_user(s, 2, "end_user")
    add_access(s, CAM, owner, owner.id)
    add_access(s, CAM, eu, owner.id, "photos_stream")              # 舊：photos_stream 不能改設定
    set_member(s, eu, env["eu_org"], "end_user.manager")
    grant_camera(s, CAM, env["eu_org"].id, env["org"].id, "full"); s.commit()  # 新：full
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                                 current_user=eu, db=s))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("settings", "deny", "allow")


def test_delete_camera(env):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    add_access(s, CAM, owner, owner.id)
    set_member(s, owner, env["org"], "reseller.manager")
    s.add(RolePolicy(feature_key="camera.delete.own", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.delete_camera(CAM, confirm=True, current_user=owner, db=s))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("device", "deny", "allow")


def test_nas_download(env):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    guest = add_user(s, 2)
    add_access(s, CAM, guest, owner.id, "stream_only", invitation_id=5)   # 舊：stream_only 不能下載
    grant_guest(s, CAM, guest.id, "photos_stream"); s.commit()            # 新：可下載
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.resolve_nas_token(s, guest, CAM, feature="photos.download"))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("download", "deny", "allow")


def test_create_camera(env):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, env["org"], "reseller.manager")
    s.add(RolePolicy(feature_key="camera.create", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.create_camera(FakeRequest("POST"), current_user=owner, db=s))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.camera_id, d.action, d.legacy_result, d.new_result) == (0, "pair", "deny", "allow")


def test_create_invitation(env):
    from routers.invitations import CreateInvitationBody, create_invitation
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    add_access(s, CAM, owner, owner.id)
    set_member(s, owner, env["org"], "reseller.manager")
    s.add(RolePolicy(feature_key="camera.share.own", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    body = CreateInvitationBody(camera_id=CAM, camera_name="cam", permission_level="stream_only",
                                is_public=True)
    with pytest.raises(HTTPException) as e:
        create_invitation(body, db=s, current_user=owner)
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("link", "deny", "allow")


def test_legacy_mode_wiring_records_nothing(env):
    s = env["s"]
    ps.set_engine_mode(s, "legacy")
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "stream_only"); s.commit()
    with pytest.raises(HTTPException):
        asyncio.run(cameras_mod.get_camera(CAM, current_user=guest, db=s))
    s.expire_all()
    assert s.query(PermissionDiff).count() == 0
