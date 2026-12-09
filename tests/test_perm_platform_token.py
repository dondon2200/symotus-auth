"""子專案 3 Task 5：new 模式閘門通過後，轉送 Camera Backend 一律用平台 token，並記真實操作者。
legacy／shadow 維持原本「本人 → 授權人 → admin」找法，不寫新稽核。"""
import asyncio

import pytest

import permissions.settings as ps
import routers.cameras as cameras_mod
from models import AuditLog, RolePolicy
from permissions.catalog import invalidate_role_actions_cache
from permissions.shadow import reset_throttle
from permissions.writes import create_org, grant_camera, grant_guest, set_member, set_ownership
from policies import invalidate_cache
from role_policies import invalidate_role_cache
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user, add_access

CAM = 7
CALLS: list = []


class FakeRequest:
    def __init__(self, method="GET", query=None):
        self.method = method
        self.headers = {}
        self.query_params = query or {}

    async def body(self):
        return b"{}"


class _Resp:
    status_code = 200
    content = b"{}"
    text = "{}"
    headers = {"content-type": "application/json"}

    def json(self):
        return {}


class _RecordingClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def _rec(self, method, url, **k):
        CALLS.append((method.upper(), url, (k.get("headers") or {}).get("Authorization")))
        return _Resp()

    async def get(self, url, **k): return await self._rec("GET", url, **k)
    async def post(self, url, **k): return await self._rec("POST", url, **k)
    async def put(self, url, **k): return await self._rec("PUT", url, **k)
    async def delete(self, url, **k): return await self._rec("DELETE", url, **k)
    async def request(self, method, url, **k): return await self._rec(method, url, **k)


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    for f in (ps.invalidate, reset_throttle, invalidate_role_actions_cache, invalidate_lock_cache,
              invalidate_cache, invalidate_role_cache):
        f()
    CALLS.clear()

    async def tok(user):
        if user.camera_email == "admin@timelapse.com" and user.camera_user_id:
            assert user.camera_user_id != 0
            return "platform"
        return f"own-{user.id}"

    async def admin_fb(user_id=0):
        return "adminfb"
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", tok)
    monkeypatch.setattr(cameras_mod, "_get_admin_camera_token", admin_fb)
    monkeypatch.setattr(cameras_mod.httpx, "AsyncClient", _RecordingClient)
    s = factory()
    org = create_org(s, "甲代理", "reseller")
    set_ownership(s, CAM, org.id)
    owner = add_user(s, 1, "reseller")
    add_access(s, CAM, owner, owner.id)
    set_member(s, owner, org, "reseller.manager")
    s.commit()
    yield dict(s=s, owner=owner, org=org)
    s.close()
    ps.invalidate(); reset_throttle(); invalidate_cache(); invalidate_role_cache()


def _mode(env, mode):
    ps.set_engine_mode(env["s"], mode)


def _auths():
    return {c[2] for c in CALLS}


def _audit(s, action):
    s.expire_all()
    return s.query(AuditLog).filter(AuditLog.action == action).all()


def test_new_proxy_write_uses_platform_and_audits_actor(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                             current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    [a] = _audit(s, "camera_write")
    assert a.actor_id == owner.id and a.target_id == CAM
    assert "path=timesnap" in a.detail and "method=PUT" in a.detail


def test_new_proxy_rename_audit_path_placeholder(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="",
                                             current_user=owner, db=s))
    [a] = _audit(s, "camera_write")
    assert "path=(rename)" in a.detail


def test_new_proxy_get_uses_platform_without_audit(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("GET"), path="timesnap",
                                             current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    assert _audit(s, "camera_write") == []


def test_shadow_proxy_write_unchanged(env):
    _mode(env, "shadow")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                             current_user=owner, db=s))
    assert _auths() == {"Bearer own-1"}
    assert _audit(s, "camera_write") == []


def test_new_get_camera_uses_platform(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.get_camera(CAM, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}


def test_new_create_camera_uses_platform(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    s.add(RolePolicy(feature_key="camera.create", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    asyncio.run(cameras_mod.create_camera(FakeRequest("POST"), current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}


def test_new_delete_uses_platform_and_audits(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    s.add(RolePolicy(feature_key="camera.delete.own", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    asyncio.run(cameras_mod.delete_camera(CAM, confirm=True, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    [a] = _audit(s, "camera_delete")
    assert a.actor_id == owner.id and a.target_id == CAM


def test_new_unbind_uses_platform_and_audits(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.unbind_camera(CAM, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    [a] = _audit(s, "camera_unbind")
    assert a.actor_id == owner.id and a.target_id == CAM


def test_shadow_unbind_unchanged(env):
    _mode(env, "shadow")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.unbind_camera(CAM, current_user=owner, db=s))
    assert _auths() == {"Bearer own-1"}
    assert _audit(s, "camera_unbind") == []


def test_new_nas_token_with_camera_uses_platform(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    assert asyncio.run(cameras_mod.resolve_nas_token(s, owner, CAM, "photos.view")) == "platform"


def test_new_nas_token_without_camera_keeps_user_scope(env):
    """沒指定相機的清單查詢沒有閘門，不能換成平台 token（會看到全部相機的照片）。"""
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    assert asyncio.run(cameras_mod.resolve_nas_token(s, owner, None, "photos.view")) == "own-1"


def test_shadow_nas_token_unchanged(env):
    _mode(env, "shadow")
    s, owner = env["s"], env["owner"]
    assert asyncio.run(cameras_mod.resolve_nas_token(s, owner, CAM, "photos.view")) == "own-1"


def test_new_nas_image_uses_platform(env, monkeypatch):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]

    async def fake_resolve(db, serial):
        return CAM
    monkeypatch.setattr(cameras_mod, "resolve_serial", fake_resolve)
    req = FakeRequest("GET", {"path": "/homes/firmness/S1/a.jpg", "thumbnail": "1"})
    asyncio.run(cameras_mod.nas_image(req, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}


def test_new_mode_platform_token_missing_fails_5xx_not_uid0(env, monkeypatch):
    """換不到平台 token：502，且不得改打任何其他 token。"""
    from fastapi import HTTPException
    _mode(env, "new")
    s, owner = env["s"], env["owner"]

    async def none(user):
        return ""
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", none)
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                                 current_user=owner, db=s))
    assert e.value.status_code == 502
    assert CALLS == []
