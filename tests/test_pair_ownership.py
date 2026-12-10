"""新增相機時直接把相機歸給操作者的二房東組織（2026-12-11）。

以前歸屬要等背景同步（commit 後至少 1 秒再全量同步）才補上；new 模式下這段空窗內
對新相機的設定（配對第一步的預設方向、第二步取名字）會被閘門擋下。
"""
import asyncio

import pytest

import permissions.settings as ps
import routers.cameras as cameras_mod
from models import CameraOwnership
from permissions.catalog import invalidate_role_actions_cache
from permissions.engine import can
from permissions.shadow import reset_throttle
from permissions.writes import create_org, set_member, set_ownership
from policies import invalidate_cache
from role_policies import invalidate_role_cache
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user

NEW_CAM = 99
STATUS = {"code": 201}


class FakeRequest:
    method = "POST"
    headers: dict = {}
    query_params: dict = {}

    async def body(self):
        return b"{}"


class _Resp:
    def __init__(self, code, body):
        self.status_code = code
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


class _Client:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **k):
        if STATUS["code"] in (200, 201):
            return _Resp(STATUS["code"], {"id": NEW_CAM})
        return _Resp(STATUS["code"], {"detail": "boom"})


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    for f in (ps.invalidate, reset_throttle, invalidate_role_actions_cache, invalidate_lock_cache,
              invalidate_cache, invalidate_role_cache):
        f()
    STATUS["code"] = 201

    async def tok(user=None, **k):
        return "tok"
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", tok)
    monkeypatch.setattr(cameras_mod, "_get_admin_camera_token", tok)
    monkeypatch.setattr(cameras_mod.httpx, "AsyncClient", _Client)
    s = factory()
    org = create_org(s, "甲代理", "reseller")
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, org, "reseller.manager")
    s.commit()
    yield dict(s=s, owner=owner, org=org)
    s.close()
    ps.invalidate(); reset_throttle(); invalidate_cache(); invalidate_role_cache()


def _pair(env):
    return asyncio.run(cameras_mod.create_camera(FakeRequest(), current_user=env["owner"], db=env["s"]))


def _owner_row(s):
    s.expire_all()
    return s.get(CameraOwnership, NEW_CAM)


@pytest.mark.parametrize("mode", ["new", "shadow"])
def test_pairing_sets_ownership_immediately(env, mode):
    ps.set_engine_mode(env["s"], mode)
    r = _pair(env)
    assert r.status_code == 201
    row = _owner_row(env["s"])
    assert row is not None and row.reseller_org_id == env["org"].id
    assert row.source == "sync"   # 與背景同步算出的結果相同，之後同步仍可修正


def test_new_mode_can_configure_right_after_pairing(env):
    ps.set_engine_mode(env["s"], "new")
    _pair(env)
    assert can(env["s"], env["owner"], "settings", NEW_CAM).allowed


def test_backend_failure_sets_no_ownership(env):
    ps.set_engine_mode(env["s"], "new")
    STATUS["code"] = 500
    _pair(env)
    assert _owner_row(env["s"]) is None


def test_manual_ownership_not_overwritten(env):
    s = env["s"]
    ps.set_engine_mode(s, "new")
    other = create_org(s, "乙代理", "reseller")
    set_ownership(s, NEW_CAM, other.id, source="manual"); s.commit()
    _pair(env)
    row = _owner_row(s)
    assert row.reseller_org_id == other.id and row.source == "manual"


def test_admin_pairing_creates_no_ownership(env):
    s = env["s"]
    ps.set_engine_mode(s, "new")
    admin_org = create_org(s, "Symotus", "admin")
    admin = add_user(s, 2, "symotus_admin")
    set_member(s, admin, admin_org, "admin.sysadmin"); s.commit()
    asyncio.run(cameras_mod.create_camera(FakeRequest(), current_user=admin, db=s))
    assert _owner_row(s) is None   # 平台直營由同步處理，平台本來就看得到全部
