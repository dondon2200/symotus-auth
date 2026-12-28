"""新增相機時直接把相機歸給操作者的二房東組織（2026-12-11）。

歸屬沒有立刻寫入的話，配對第一步的預設方向、第二步取名字都會被閘門擋下。
"""
import asyncio

import pytest

from services import camera_backend
import routers.cameras as cameras_mod
from models import CameraOwnership
from permissions.catalog import invalidate_role_actions_cache
from permissions.engine import can
from permissions.writes import create_org, set_member, set_ownership
from policies import invalidate_cache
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
    for f in (invalidate_role_actions_cache, invalidate_lock_cache,
              invalidate_cache):
        f()
    STATUS["code"] = 201

    async def tok(user=None, **k):
        return "tok"
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", tok)
    monkeypatch.setattr(camera_backend, "_get_admin_camera_token", tok)
    monkeypatch.setattr(camera_backend.httpx, "AsyncClient", _Client)
    s = factory()
    org = create_org(s, "甲代理", "reseller")
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, org, "reseller.manager")
    s.commit()
    yield dict(s=s, owner=owner, org=org)
    s.close()
    invalidate_cache()


def _pair(env):
    return asyncio.run(cameras_mod.create_camera(FakeRequest(), current_user=env["owner"], db=env["s"]))


def _owner_row(s):
    s.expire_all()
    return s.get(CameraOwnership, NEW_CAM)


def test_pairing_sets_ownership_immediately(env):
    r = _pair(env)
    assert r.status_code == 201
    row = _owner_row(env["s"])
    assert row is not None and row.reseller_org_id == env["org"].id
    assert row.source == "sync"


def test_pairing_turns_on_notify_for_operator(env):
    from services.notify_prefs import is_enabled
    _pair(env)
    assert is_enabled(env["s"], env["owner"].id, NEW_CAM)


def test_can_configure_right_after_pairing(env):
    _pair(env)
    assert can(env["s"], env["owner"], "settings", NEW_CAM).allowed


def test_backend_failure_sets_no_ownership(env):
    STATUS["code"] = 500
    _pair(env)
    assert _owner_row(env["s"]) is None


def test_manual_ownership_not_overwritten(env):
    s = env["s"]
    other = create_org(s, "乙代理", "reseller")
    set_ownership(s, NEW_CAM, other.id, source="manual"); s.commit()
    _pair(env)
    row = _owner_row(s)
    assert row.reseller_org_id == other.id and row.source == "manual"


def test_admin_pairing_creates_no_ownership(env):
    s = env["s"]
    admin_org = create_org(s, "Symotus", "admin")
    admin = add_user(s, 2, "symotus_admin")
    set_member(s, admin, admin_org, "admin.sysadmin"); s.commit()
    asyncio.run(cameras_mod.create_camera(FakeRequest(), current_user=admin, db=s))
    assert _owner_row(s) is None   # 平台直營沒有歸屬列，平台本來就看得到全部
