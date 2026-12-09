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
    text = "{}"
    headers = {"content-type": "application/json"}

    def __init__(self, body=None):
        self._body = {} if body is None else body
        self.content = b"{}"

    def json(self):
        return self._body


BAD_SHAPE: set = set()   # 要回傳形狀不符內容的 URL 結尾


def _body_for(url, auth, params=None):
    if any(url.endswith(s) for s in BAD_SHAPE):
        return {"unexpected": "shape"}
    """模擬 Camera Backend：平台 token 看得到全部相機；本人 token 只看得到自己帳號名下（測試中為空）。"""
    plat = auth == "Bearer platform"
    if url.endswith("/api/cameras"):
        return {"cameras": [{"id": 7, "project_id": 25}, {"id": 8, "project_id": 2}] if plat else []}
    if url.endswith("/thumbnails/latest"):
        want = str((params or {}).get("ids", "7,8")).split(",")
        return {k: v for k, v in {"7": "a", "8": "b"}.items() if k in want} if plat else {}
    if url.endswith("/timer-status"):
        return {"cameras": [{"camera_id": 7}, {"camera_id": 8}] if plat else []}
    if url.endswith("/api/projects"):
        # 模擬 CB 分頁：預設 limit=20、最大 100；全平台共 30 個專案
        if not plat:
            return {"projects": [], "total": 0}
        skip, limit = int((params or {}).get("skip", 0)), min(int((params or {}).get("limit", 20)), 100)
        allp = [{"id": i} for i in range(1, 31)]
        return {"projects": allp[skip:skip + limit], "total": len(allp)}
    return {}


class _RecordingClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def _rec(self, method, url, **k):
        auth = (k.get("headers") or {}).get("Authorization")
        CALLS.append((method.upper(), url, auth))
        return _Resp(_body_for(url, auth, k.get("params")))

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


@pytest.fixture()
def member(env):
    """只靠組織成員資格（reseller.member）看得到 CAM 7，沒有任何 camera_access；CAM 8 屬別的組織。"""
    s = env["s"]
    other = create_org(s, "乙代理", "reseller")
    set_ownership(s, 8, other.id)
    m = add_user(s, 2, "reseller")
    set_member(s, m, env["org"], "reseller.sales")
    s.commit()
    return m


@pytest.fixture(autouse=True)
def _clear_bad_shape():
    BAD_SHAPE.clear()
    yield
    BAD_SHAPE.clear()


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


# ── 清單類端點（沒有單台閘門）：new 模式平台 token 抓全量，再依 visible 過濾 ──

def test_new_list_cameras_member_sees_own_org_only(env, member):
    _mode(env, "new")
    r = asyncio.run(cameras_mod.list_cameras(current_user=member, db=env["s"]))
    assert [c["id"] for c in r["cameras"]] == [7]
    assert _auths() == {"Bearer platform"}


def test_legacy_list_cameras_member_sees_nothing(env, member):
    r = asyncio.run(cameras_mod.list_cameras(current_user=member, db=env["s"]))
    assert r["cameras"] == []
    assert "Bearer platform" not in _auths()


def test_new_thumbnails_member_org_camera_only(env, member):
    _mode(env, "new")
    r = asyncio.run(cameras_mod.get_thumbnails(ids="7,8", current_user=member, db=env["s"]))
    assert list(r) == ["7"]
    assert _auths() == {"Bearer platform"}


def test_legacy_thumbnails_member_nothing(env, member):
    r = asyncio.run(cameras_mod.get_thumbnails(ids="7,8", current_user=member, db=env["s"]))
    assert r == {}


def test_new_timer_status_member_org_camera_only(env, member):
    _mode(env, "new")
    r = asyncio.run(cameras_mod.get_timer_status(current_user=member, db=env["s"]))
    assert [c["camera_id"] for c in r["cameras"]] == [7]
    assert _auths() == {"Bearer platform"}


def test_new_projects_member_org_projects_only(env, member):
    _mode(env, "new")
    r = asyncio.run(cameras_mod.list_projects(current_user=member, db=env["s"]))
    assert [p["id"] for p in r["projects"]] == [25]   # 第 25 個在 CB 預設第一頁（20 筆）之外
    assert r["total"] == 1
    assert _auths() == {"Bearer platform"}


def test_new_proxy_audit_has_backend_status(env):
    _mode(env, "new")
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                             current_user=owner, db=s))
    [a] = _audit(s, "camera_write")
    assert "status=200" in a.detail


def test_new_timer_status_bad_shape_fails_closed(env, member):
    _mode(env, "new")
    BAD_SHAPE.add("/timer-status")
    r = asyncio.run(cameras_mod.get_timer_status(current_user=member, db=env["s"]))
    assert r["cameras"] == [] and r["total"] == 0
    assert "unexpected" not in r


def test_new_projects_bad_shape_fails_closed(env, member):
    _mode(env, "new")
    BAD_SHAPE.add("/api/projects")
    r = asyncio.run(cameras_mod.list_projects(current_user=member, db=env["s"]))
    assert r["projects"] == [] and r["total"] == 0
    assert "unexpected" not in r
