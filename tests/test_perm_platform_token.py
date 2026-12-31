"""閘門通過後，轉送 Camera Backend 一律用平台 token，並記真實操作者。"""
import asyncio

import pytest

from routers import camera_media
from routers import camera_projects
from services import camera_backend
import routers.cameras as cameras_mod
from models import AuditLog, GuestGrant, Organization
from permissions.catalog import invalidate_role_actions_cache
from permissions.writes import active_grant, create_org, set_member, set_ownership
from policies import invalidate_cache
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import add_user, customer_camera, guest_camera, join_platform, make_factory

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
    for f in (invalidate_role_actions_cache, invalidate_lock_cache,
              invalidate_cache):
        f()
    CALLS.clear()

    async def tok(user):
        if user.camera_email == "admin@timelapse.com" and user.camera_user_id:
            assert user.camera_user_id != 0
            return "platform"
        return f"own-{user.id}"

    async def admin_fb(user_id=0):
        return "adminfb"
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", tok)
    monkeypatch.setattr(camera_backend, "_get_admin_camera_token", admin_fb)
    monkeypatch.setattr(camera_backend.httpx, "AsyncClient", _RecordingClient)
    s = factory()
    org = create_org(s, "甲代理", "reseller")
    set_ownership(s, CAM, org.id)
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, org, "reseller.manager")
    s.commit()
    yield dict(s=s, owner=owner, org=org)
    s.close()
    invalidate_cache()


@pytest.fixture()
def member(env):
    """只靠組織成員資格（reseller.member）看得到 CAM 7，CAM 8 屬別的組織。"""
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


def _auths():
    return {c[2] for c in CALLS}


def _audit(s, action):
    s.expire_all()
    return s.query(AuditLog).filter(AuditLog.action == action).all()


def test_proxy_write_uses_platform_and_audits_actor(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                             current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    [a] = _audit(s, "camera_write")
    assert a.actor_id == owner.id and a.target_id == CAM
    assert "path=timesnap" in a.detail and "method=PUT" in a.detail


def test_proxy_rename_audit_path_placeholder(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="",
                                             current_user=owner, db=s))
    [a] = _audit(s, "camera_write")
    assert "path=(rename)" in a.detail


def test_proxy_get_uses_platform_without_audit(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("GET"), path="timesnap",
                                             current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    assert _audit(s, "camera_write") == []


def test_get_camera_uses_platform(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.get_camera(CAM, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}


def test_create_camera_uses_platform(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.create_camera(FakeRequest("POST"), current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}


def test_delete_uses_platform_and_audits(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.delete_camera(CAM, confirm=True, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    [a] = _audit(s, "camera.delete")
    assert a.actor_id == owner.id and a.target_id == CAM


def test_delete_clears_auth_side_data(env):
    from models import CameraNotifyPref, CameraOwnership
    from services.notify_prefs import set_pref
    s, owner = env["s"], env["owner"]
    guest = add_user(s, 8); guest_camera(s, CAM, guest); set_pref(s, guest.id, CAM, True); s.commit()
    asyncio.run(cameras_mod.delete_camera(CAM, confirm=True, current_user=owner, db=s))
    assert s.get(CameraOwnership, CAM) is None
    assert s.query(CameraNotifyPref).filter_by(camera_id=CAM).count() == 0
    assert s.query(GuestGrant).filter_by(camera_id=CAM).one().revoke_reason == "camera_deleted"


def test_only_platform_and_owner_can_delete_or_replace(env):
    """客戶組織就算拿到「全功能管理」也不能刪相機、換裝置；沒有關係的人連存在都不知道。"""
    from fastapi import HTTPException
    s = env["s"]
    eu = add_user(s, 6); customer_camera(s, CAM, eu, "full", reseller=env["owner"])
    stranger = add_user(s, 7, "reseller")
    for user, code in ((eu, 403), (stranger, 404)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(cameras_mod.delete_camera(CAM, confirm=True, current_user=user, db=s))
        assert e.value.status_code == code
        with pytest.raises(HTTPException) as e:
            asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("POST"), path="replace-device",
                                                     current_user=user, db=s))
        assert e.value.status_code == code
    assert CALLS == []


# ── 解除綁定：平台／負責二房東真的解綁；客戶組織撤整組授權；訪客只離開自己 ──

def test_unbind_by_owner_returns_camera_to_platform(env):
    from models import CameraOwnership
    s, owner = env["s"], env["owner"]
    eu = add_user(s, 6); customer_camera(s, CAM, eu, "full", reseller=owner)
    asyncio.run(cameras_mod.unbind_camera(CAM, current_user=owner, db=s))
    s.expire_all()
    assert s.get(CameraOwnership, CAM).reseller_org_id is None
    assert active_grant(s, CAM, eu.org_id) is None          # 舊二房東發的授權一併撤銷


def test_unbind_by_guest_only_leaves(env):
    from permissions.engine import can
    s, owner = env["s"], env["owner"]
    g1, g2 = add_user(s, 6), add_user(s, 7)
    guest_camera(s, CAM, g1); guest_camera(s, CAM, g2)
    asyncio.run(cameras_mod.unbind_camera(CAM, current_user=g1, db=s))
    assert not can(s, g1, "view", CAM).allowed
    assert can(s, g2, "view", CAM).allowed and can(s, owner, "device", CAM).allowed
    assert CALLS == []                                      # 沒有動到 Camera Backend


def test_unbind_by_customer_needs_full_level_and_manager(env):
    from fastapi import HTTPException
    s, owner = env["s"], env["owner"]
    mgr = add_user(s, 6); customer_camera(s, CAM, mgr, "photos_stream", reseller=owner)
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.unbind_camera(CAM, current_user=mgr, db=s))
    assert e.value.status_code == 403
    customer_camera(s, CAM, mgr, "full", reseller=owner)
    viewer = add_user(s, 7); set_member(s, viewer, s.get(Organization, mgr.org_id), "end_user.viewer"); s.commit()
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.unbind_camera(CAM, current_user=viewer, db=s))
    assert e.value.status_code == 403
    asyncio.run(cameras_mod.unbind_camera(CAM, current_user=mgr, db=s))
    assert active_grant(s, CAM, mgr.org_id) is None and CALLS == []


def test_unbind_by_stranger_404(env):
    from fastapi import HTTPException
    s = env["s"]
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.unbind_camera(CAM, current_user=add_user(s, 6), db=s))
    assert e.value.status_code == 404 and CALLS == []


def test_list_marks_shared_cameras(env):
    s, owner = env["s"], env["owner"]
    eu = add_user(s, 6); customer_camera(s, CAM, eu, "photos_stream", reseller=owner)
    guest = add_user(s, 7); guest_camera(s, CAM, guest, "stream_only")
    out = {}
    for u in (owner, eu, guest):
        [c] = asyncio.run(cameras_mod.list_cameras(current_user=u, db=s))["cameras"]
        out[u.id] = (c["is_shared"], c["permission_level"])
    assert out == {1: (False, "full"), 6: (True, "photos_stream"), 7: (True, "stream_only")}


def test_unbind_uses_platform_and_audits(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.unbind_camera(CAM, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}
    [a] = _audit(s, "camera_unbind")
    assert a.actor_id == owner.id and a.target_id == CAM


def test_nas_token_with_camera_uses_platform(env):
    s, owner = env["s"], env["owner"]
    assert asyncio.run(camera_media.resolve_nas_token(s, owner, CAM, "photos.view")) == "platform"


def test_nas_token_without_camera_is_platform_only(env):
    """沒指定相機的清單查詢沒有閘門，平台 token 會看到全部相機的照片，所以只開放給平台成員。"""
    from fastapi import HTTPException
    s, owner = env["s"], env["owner"]
    with pytest.raises(HTTPException) as e:
        asyncio.run(camera_media.resolve_nas_token(s, owner, None, "photos.view"))
    assert e.value.status_code == 404 and CALLS == []
    admin = add_user(s, 9, "symotus_admin"); join_platform(s, admin)
    assert asyncio.run(camera_media.resolve_nas_token(s, admin, None, "photos.view")) == "platform"


def test_nas_images_forwards_only_known_params(env, monkeypatch):
    """folder_path 之類的路徑參數不可由使用者指定：平台 token 讀得到所有相機的資料夾。"""
    s, owner = env["s"], env["owner"]
    seen = {}

    async def fake_list(tok, camera_id, params):
        seen.update(params)
        return {}
    monkeypatch.setattr(camera_media, "list_nas_images_backend", fake_list)
    req = FakeRequest("GET", {"camera_id": str(CAM), "limit": "5", "folder_path": "/homes/firmness/OTHER"})
    asyncio.run(camera_media.nas_images(req, current_user=owner, db=s))
    assert seen == {"camera_id": str(CAM), "limit": "5"}


def test_nas_image_uses_platform(env, monkeypatch):
    s, owner = env["s"], env["owner"]

    async def fake_resolve(db, serial):
        return [CAM]
    monkeypatch.setattr(camera_media, "resolve_serial_cameras", fake_resolve)

    async def fake_stream(url, *, headers, params):
        CALLS.append(("GET", url, headers["Authorization"]))
    monkeypatch.setattr(camera_media, "stream_image", fake_stream)
    req = FakeRequest("GET", {"path": "/homes/firmness/S1/a.jpg", "thumbnail": "1"})
    asyncio.run(camera_media.nas_image(req, current_user=owner, db=s))
    assert _auths() == {"Bearer platform"}


def test_platform_token_missing_fails_5xx_not_uid0(env, monkeypatch):
    """換不到平台 token：502，且不得改打任何其他 token。"""
    from fastapi import HTTPException
    s, owner = env["s"], env["owner"]

    async def none(user):
        return ""
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", none)
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                                 current_user=owner, db=s))
    assert e.value.status_code == 502
    assert CALLS == []


# ── 清單類端點（沒有單台閘門）：平台 token 抓全量，再依 visible 過濾 ──

def test_list_cameras_member_sees_own_org_only(env, member):
    r = asyncio.run(cameras_mod.list_cameras(current_user=member, db=env["s"]))
    assert [c["id"] for c in r["cameras"]] == [7]
    assert _auths() == {"Bearer platform"}


def test_thumbnails_member_org_camera_only(env, member):
    r = asyncio.run(camera_media.get_thumbnails(ids="7,8", current_user=member, db=env["s"]))
    assert list(r) == ["7"]
    assert _auths() == {"Bearer platform"}


def test_timer_status_member_org_camera_only(env, member):
    r = asyncio.run(camera_projects.get_timer_status(current_user=member, db=env["s"]))
    assert [c["camera_id"] for c in r["cameras"]] == [7]
    assert _auths() == {"Bearer platform"}


def test_projects_member_org_projects_only(env, member):
    r = asyncio.run(camera_projects.list_projects(current_user=member, db=env["s"]))
    assert [p["id"] for p in r["projects"]] == [25]   # 第 25 個在 CB 預設第一頁（20 筆）之外
    assert r["total"] == 1
    assert _auths() == {"Bearer platform"}


def test_proxy_audit_has_backend_status(env):
    s, owner = env["s"], env["owner"]
    asyncio.run(cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                             current_user=owner, db=s))
    [a] = _audit(s, "camera_write")
    assert "status=200" in a.detail


def test_timer_status_bad_shape_fails_closed(env, member):
    BAD_SHAPE.add("/timer-status")
    r = asyncio.run(camera_projects.get_timer_status(current_user=member, db=env["s"]))
    assert r["cameras"] == [] and r["total"] == 0
    assert "unexpected" not in r


def test_projects_bad_shape_fails_closed(env, member):
    BAD_SHAPE.add("/api/projects")
    r = asyncio.run(camera_projects.list_projects(current_user=member, db=env["s"]))
    assert r["projects"] == [] and r["total"] == 0
    assert "unexpected" not in r
