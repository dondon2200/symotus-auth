"""13 個閘門都掛上影子比對，且舊規則的結果不變（規格 §6、§9）。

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



# ── 2026-12-07 擴大覆蓋：7 個閘門 ─────────────────────────────────────────────

def _extra_tables(s):
    from models import CameraAccessRequest, TimelapsJob, UserLineAccount
    for t in (CameraAccessRequest.__table__, TimelapsJob.__table__, UserLineAccount.__table__):
        t.create(s.get_bind(), checkfirst=True)


def _owner_reseller(env, id=1):
    owner = add_user(env["s"], id, "reseller")
    set_member(env["s"], owner, env["org"], "reseller.manager")
    return owner


def _customer(env, id=2):
    eu = add_user(env["s"], id, "end_user")
    set_member(env["s"], eu, env["eu_org"], "end_user.manager")
    return eu


def test_live_frame_url(env):
    s = env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "photos_stream"); s.commit()     # 新：訪客可串流；舊：沒有 camera_access
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.get_live_frame_url(CAM, current_user=guest, db=s))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("stream", "deny", "allow")


def test_notify_subscribe(env):
    s = env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "photos_stream"); s.commit()
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.subscribe_online_notification(CAM, current_user=guest, db=s))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("view", "deny", "allow")


def test_unbind_by_owner_reseller(env):
    s = env["s"]
    owner = _owner_reseller(env); s.commit()                        # 新：負責代理商可 device；舊：沒有 camera_access
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.unbind_camera(CAM, current_user=owner, db=s))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("device", "deny", "allow")


def test_unbind_leaving_own_access_compared_as_view(env):
    """end_user 解除綁定只是移除自己的授權：子專案 3 起以 view 比對（刻意，讓離開路徑也有新規則觀察）。"""
    s = env["s"]
    owner = _owner_reseller(env)
    eu = _customer(env)
    add_access(s, CAM, eu, owner.id, "full"); s.commit()           # 舊：full 可解除；新：客戶沒有 device
    result = asyncio.run(cameras_mod.unbind_camera(CAM, current_user=eu, db=s))
    assert result["success"] is True
    s.expire_all()
    [d] = s.query(PermissionDiff).all()                                    # 剛好一筆 view，沒有 device 比對
    assert d.action == "view"


def test_grant_to_managed_user(env):
    from routers.users import grant_access_to_managed_user
    s = env["s"]
    owner = _owner_reseller(env)
    _customer(env)
    for key in ("account.grant_access", "camera.share.own"):
        s.add(RolePolicy(feature_key=key, role="reseller", allowed=False))
    s.commit(); invalidate_role_cache()
    with pytest.raises(HTTPException) as e:
        asyncio.run(grant_access_to_managed_user({"camera_id": CAM, "user_id": 2}, db=s, current_user=owner))
    assert e.value.status_code == 403
    d = _only_diff(s)
    assert (d.camera_id, d.action, d.legacy_result, d.new_result) == (CAM, "grant", "deny", "allow")


def test_grant_camera_access(env):
    from routers.users import grant_camera_access
    s = env["s"]
    owner = _owner_reseller(env)                                    # 舊：沒有 camera_access，不能分享
    _customer(env); s.commit()
    with pytest.raises(HTTPException) as e:
        grant_camera_access(CAM, {"user_id": 2}, db=s, current_user=owner)
    assert e.value.status_code in (403, 404)
    d = _only_diff(s)
    assert (d.camera_id, d.action, d.legacy_result, d.new_result) == (CAM, "grant", "deny", "allow")


def test_approve_access_request(env):
    from models import CameraAccessRequest
    from routers.access_requests import ApproveBody, approve_access_request
    s = env["s"]
    _extra_tables(s)
    owner = _owner_reseller(env)                                    # 舊：沒有 full 授權，不能核准
    eu = _customer(env)
    req = CameraAccessRequest(camera_id=CAM, requester_id=eu.id, status="pending")
    s.add(req); s.commit()
    with pytest.raises(HTTPException) as e:
        asyncio.run(approve_access_request(req.id, ApproveBody(), db=s, current_user=owner))
    assert e.value.status_code == 404
    d = _only_diff(s)
    assert (d.camera_id, d.action, d.legacy_result, d.new_result) == (CAM, "grant", "deny", "allow")


def test_video_share(env):
    from models import TimelapsJob
    from routers.jobs import VideoShareRequest, create_video_share
    s = env["s"]
    _extra_tables(s)
    owner = _owner_reseller(env)                                    # 舊：不是建立者、沒有 camera_access
    other = add_user(s, 3, "reseller")
    s.add(TimelapsJob(user_id=other.id, job_id="j1", camera_id=CAM, status="completed")); s.commit()
    with pytest.raises(HTTPException) as e:
        create_video_share(VideoShareRequest(kind="camera", job_id="j1"), db=s, current_user=owner)
    assert e.value.status_code == 404
    d = _only_diff(s)
    assert (d.action, d.legacy_result, d.new_result) == ("link", "deny", "allow")


# ── 子專案 3：new 模式（新規則決定，舊檢查跳過）──────────────────────────────

class _NoNetwork:
    """取代 httpx.AsyncClient：任何連線都丟 ConnectError，代表「已過閘門、到了打 Camera Backend 那一步」。"""
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def _boom(self, *a, **k):
        import httpx
        raise httpx.ConnectError("測試用：不連外")

    get = post = put = delete = request = _boom


@pytest.fixture()
def fake_backend(monkeypatch):
    async def tok(*a, **k):
        return "tok"
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", tok)
    monkeypatch.setattr(cameras_mod, "_get_admin_camera_token", tok)
    monkeypatch.setattr(cameras_mod.httpx, "AsyncClient", _NoNetwork)


def _passes_gate(fn) -> None:
    """要求跑過閘門：只容許「打 Camera Backend 時連線失敗」；
    任何 403／404（含舊檢查的訊息）與 NameError／AttributeError 等程式錯誤都算失敗。"""
    import httpx
    try:
        r = fn()
        if asyncio.iscoroutine(r):
            asyncio.run(r)
    except httpx.ConnectError:
        pass


@pytest.fixture()
def new_env(env):
    ps.set_engine_mode(env["s"], "new")
    return env


def test_new_mode_stranger_gets_404(new_env):
    s = new_env["s"]
    stranger = add_user(s, 9, "reseller")
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.get_camera(CAM, current_user=stranger, db=s))
    assert e.value.status_code == 404
    s.expire_all()
    assert s.query(PermissionDiff).count() == 0      # new 模式不寫影子差異


def test_new_mode_get_camera_allows_guest(new_env, fake_backend):
    s = new_env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "stream_only"); s.commit()
    _passes_gate(lambda: cameras_mod.get_camera(CAM, current_user=guest, db=s))


def test_new_mode_proxy_write(new_env, fake_backend):
    s = new_env["s"]
    owner = add_user(s, 1, "reseller")
    eu = add_user(s, 2, "end_user")
    add_access(s, CAM, owner, owner.id)
    add_access(s, CAM, eu, owner.id, "photos_stream")
    set_member(s, eu, new_env["eu_org"], "end_user.manager")
    grant_camera(s, CAM, new_env["eu_org"].id, new_env["org"].id, "full"); s.commit()
    _passes_gate(lambda: cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                                      current_user=eu, db=s))


def test_new_mode_delete_camera(new_env, fake_backend):
    s = new_env["s"]
    owner = add_user(s, 1, "reseller")
    add_access(s, CAM, owner, owner.id)
    set_member(s, owner, new_env["org"], "reseller.manager")
    s.add(RolePolicy(feature_key="camera.delete.own", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    _passes_gate(lambda: cameras_mod.delete_camera(CAM, confirm=True, current_user=owner, db=s))


def test_new_mode_nas_download(new_env, fake_backend):
    s = new_env["s"]
    owner = add_user(s, 1, "reseller")
    guest = add_user(s, 2)
    add_access(s, CAM, guest, owner.id, "stream_only", invitation_id=5)
    grant_guest(s, CAM, guest.id, "photos_stream"); s.commit()
    # 舊的等級檢查（stream_only 不能下載）在 new 模式必須跳過，能走到打 Camera Backend 才算過
    _passes_gate(lambda: cameras_mod.resolve_nas_token(s, guest, CAM, feature="photos.download"))


def test_new_mode_create_camera(new_env, fake_backend):
    s = new_env["s"]
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, new_env["org"], "reseller.manager")
    s.add(RolePolicy(feature_key="camera.create", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    _passes_gate(lambda: cameras_mod.create_camera(FakeRequest("POST"), current_user=owner, db=s))


def test_new_mode_create_invitation(new_env, fake_backend):
    from routers.invitations import CreateInvitationBody, create_invitation
    s = new_env["s"]
    owner = add_user(s, 1, "reseller")
    add_access(s, CAM, owner, owner.id)
    set_member(s, owner, new_env["org"], "reseller.manager")
    s.add(RolePolicy(feature_key="camera.share.own", role="reseller", allowed=False)); s.commit()
    invalidate_role_cache()
    body = CreateInvitationBody(camera_id=CAM, camera_name="cam", permission_level="stream_only",
                                is_public=True)
    _passes_gate(lambda: create_invitation(body, db=s, current_user=owner))


def test_new_mode_live_frame_url(new_env):
    s = new_env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "photos_stream"); s.commit()
    r = asyncio.run(cameras_mod.get_live_frame_url(CAM, current_user=guest, db=s))
    assert "url" in r


def test_new_mode_notify_subscribe_uses_view(new_env, fake_backend):
    s = new_env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "stream_only"); s.commit()    # stream_only 有 view
    _extra_tables(s)
    r = asyncio.run(cameras_mod.subscribe_online_notification(CAM, current_user=guest, db=s))
    assert r["subscribed"] is False and r["needs_line"] is True   # 過了閘門才會走到「需要綁 LINE」


def test_new_mode_unbind_by_owner_reseller(new_env, fake_backend):
    s = new_env["s"]
    owner = _owner_reseller(new_env); s.commit()
    _passes_gate(lambda: cameras_mod.unbind_camera(CAM, current_user=owner, db=s))


def test_new_mode_unbind_leave_requires_view(new_env):
    s = new_env["s"]
    owner = _owner_reseller(new_env)
    stranger = add_user(s, 5, "end_user")
    add_access(s, CAM, stranger, owner.id, "full"); s.commit()   # 離開路徑，但新規則看不到這台相機
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.unbind_camera(CAM, current_user=stranger, db=s))
    assert e.value.status_code == 404


def test_new_mode_grant_to_managed_user(new_env):
    from routers.users import grant_access_to_managed_user
    s = new_env["s"]
    owner = _owner_reseller(new_env)
    _customer(new_env)
    for key in ("account.grant_access", "camera.share.own"):
        s.add(RolePolicy(feature_key=key, role="reseller", allowed=False))
    s.commit(); invalidate_role_cache()
    r = asyncio.run(grant_access_to_managed_user({"camera_id": CAM, "user_id": 2}, db=s, current_user=owner))
    assert r["status"] == "created"


def test_new_mode_grant_camera_access(new_env):
    from routers.users import grant_camera_access
    s = new_env["s"]
    owner = _owner_reseller(new_env)
    _customer(new_env); s.commit()
    r = grant_camera_access(CAM, {"user_id": 2}, db=s, current_user=owner)
    assert r["message"] == "已分配相機存取權"       # target_org_id 有接上，合法代理商授權給旗下客戶通過


def test_new_mode_grant_to_other_org_denied(new_env):
    from routers.users import grant_camera_access
    s = new_env["s"]
    owner = _owner_reseller(new_env)
    other_org = create_org(s, "別家客戶", "end_user")
    x = add_user(s, 6, "end_user"); set_member(s, x, other_org, "end_user.manager"); s.commit()
    with pytest.raises(HTTPException) as e:
        grant_camera_access(CAM, {"user_id": 6}, db=s, current_user=owner)
    assert e.value.status_code == 403


def test_new_mode_approve_access_request(new_env):
    from models import CameraAccessRequest
    from routers.access_requests import ApproveBody, approve_access_request
    s = new_env["s"]
    _extra_tables(s)
    owner = _owner_reseller(new_env)
    eu = _customer(new_env)
    req = CameraAccessRequest(camera_id=CAM, requester_id=eu.id, status="pending")
    s.add(req); s.commit()
    r = asyncio.run(approve_access_request(req.id, ApproveBody(), db=s, current_user=owner))
    assert r["status"] == "approved"                  # req 有載入、後續寫入照常


def test_new_mode_approve_missing_request_is_404(new_env):
    from routers.access_requests import ApproveBody, approve_access_request
    s = new_env["s"]
    _extra_tables(s)
    owner = _owner_reseller(new_env); s.commit()
    with pytest.raises(HTTPException) as e:
        asyncio.run(approve_access_request(999, ApproveBody(), db=s, current_user=owner))
    assert e.value.status_code == 404


def test_new_mode_video_share(new_env):
    from models import TimelapsJob
    from routers.jobs import VideoShareRequest, create_video_share
    s = new_env["s"]
    _extra_tables(s)
    owner = _owner_reseller(new_env)
    other = add_user(s, 3, "reseller")
    s.add(TimelapsJob(user_id=other.id, job_id="j1", camera_id=CAM, status="completed")); s.commit()
    r = create_video_share(VideoShareRequest(kind="camera", job_id="j1"), db=s, current_user=owner)
    assert r["url"]


def test_org_id_of_by_mode(env):
    from permissions.shadow import org_id_of
    s = env["s"]
    _customer(env); s.commit()
    assert org_id_of(s, 2) == env["eu_org"].id           # shadow
    ps.set_engine_mode(s, "new")
    assert org_id_of(s, 2) == env["eu_org"].id           # new
    ps.set_engine_mode(s, "legacy")
    assert org_id_of(s, 2) is None                       # legacy 不查庫
