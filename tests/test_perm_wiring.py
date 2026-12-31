"""各端點都接上權限閘門：放行的人走得到「打 Camera Backend」那一步，其他人在閘門就被擋下。"""
import asyncio

import pytest
from fastapi import HTTPException

from routers import camera_media
from routers import camera_notify
from services import camera_backend
import routers.cameras as cameras_mod
from permissions.actions import action_for_proxy, feature_to_action
from permissions.catalog import invalidate_role_actions_cache
from permissions.writes import (
    add_reseller_customer, create_org, grant_camera, grant_guest, set_member, set_ownership,
)
from policies import invalidate_cache
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user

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
    for f in (invalidate_role_actions_cache, invalidate_lock_cache,
              invalidate_cache):
        f()

    async def no_token(*a, **k):
        return None
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", no_token)
    s = factory()
    org = create_org(s, "甲代理", "reseller")
    eu_org = create_org(s, "營造廠", "end_user")
    set_ownership(s, CAM, org.id)
    add_reseller_customer(s, org.id, eu_org.id)
    s.commit()
    yield dict(s=s, org=org, eu_org=eu_org)
    s.close()
    invalidate_cache()


def test_action_mapping():
    assert action_for_proxy("GET", "timesnap") == "view"
    assert action_for_proxy("GET", "timelapse-jobs") == "download"
    assert action_for_proxy("GET", "live-ticket") == "stream"   # 只有預覽權限的人拿不到即時影像通行證
    assert action_for_proxy("POST", "replace-device/live-ticket") == "device"
    assert action_for_proxy("PUT", "timesnap") == "settings"
    assert action_for_proxy("PUT", "") == "settings"           # 改名
    assert action_for_proxy("POST", "ptz/left") == "control"
    assert action_for_proxy("POST", "replace-device") == "device"
    assert action_for_proxy("POST", "timelapse-jobs") == "timelapse"
    assert feature_to_action("photos.download") == "download"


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
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", tok)
    monkeypatch.setattr(camera_backend, "_get_admin_camera_token", tok)
    monkeypatch.setattr(camera_backend.httpx, "AsyncClient", _NoNetwork)


def _passes_gate(fn) -> None:
    """要求跑過閘門：只容許「打 Camera Backend 時連線失敗」；
    任何 403／404 與 NameError／AttributeError 等程式錯誤都算失敗。"""
    import httpx
    try:
        r = fn()
        if asyncio.iscoroutine(r):
            asyncio.run(r)
    except httpx.ConnectError:
        pass


def test_stranger_gets_404(env):
    s = env["s"]
    stranger = add_user(s, 9, "reseller")
    with pytest.raises(HTTPException) as e:
        asyncio.run(cameras_mod.get_camera(CAM, current_user=stranger, db=s))
    assert e.value.status_code == 404


def test_get_camera_allows_guest(env, fake_backend):
    s = env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "stream_only"); s.commit()
    _passes_gate(lambda: cameras_mod.get_camera(CAM, current_user=guest, db=s))


def test_proxy_write(env, fake_backend):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    eu = add_user(s, 2, "end_user")
    set_member(s, eu, env["eu_org"], "end_user.manager")
    grant_camera(s, CAM, env["eu_org"].id, env["org"].id, "full"); s.commit()
    _passes_gate(lambda: cameras_mod.proxy_camera_api(CAM, FakeRequest("PUT"), path="timesnap",
                                                      current_user=eu, db=s))


def test_delete_camera(env, fake_backend):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, env["org"], "reseller.manager")
    s.commit()
    _passes_gate(lambda: cameras_mod.delete_camera(CAM, confirm=True, current_user=owner, db=s))


def test_nas_download(env, fake_backend):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    guest = add_user(s, 2)
    grant_guest(s, CAM, guest.id, "photos_stream"); s.commit()
    _passes_gate(lambda: camera_media.resolve_nas_token(s, guest, CAM, feature="photos.download"))


def test_create_camera(env, fake_backend):
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, env["org"], "reseller.manager")
    s.commit()
    _passes_gate(lambda: cameras_mod.create_camera(FakeRequest("POST"), current_user=owner, db=s))


def test_create_invitation(env, fake_backend):
    from routers.invitations import CreateInvitationBody, create_invitation
    s = env["s"]
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, env["org"], "reseller.manager")
    s.commit()
    body = CreateInvitationBody(camera_id=CAM, camera_name="cam", permission_level="stream_only",
                                is_public=True)
    _passes_gate(lambda: create_invitation(body, db=s, current_user=owner))


def test_live_frame_url(env):
    s = env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "photos_stream"); s.commit()
    r = camera_media.get_live_frame_url(CAM, current_user=guest, db=s)
    assert "url" in r


def test_notify_subscribe_uses_view(env, fake_backend):
    s = env["s"]
    guest = add_user(s, 1)
    grant_guest(s, CAM, guest.id, "stream_only"); s.commit()    # stream_only 有 view
    _extra_tables(s)
    r = asyncio.run(camera_notify.subscribe_online_notification(CAM, current_user=guest, db=s))
    assert r["subscribed"] is False and r["needs_line"] is True   # 過了閘門才會走到「需要綁 LINE」


def test_unbind_by_owner_reseller(env, fake_backend):
    s = env["s"]
    owner = _owner_reseller(env); s.commit()
    _passes_gate(lambda: cameras_mod.unbind_camera(CAM, current_user=owner, db=s))


def test_approve_access_request(env):
    from models import CameraAccessRequest
    from routers.access_requests import ApproveBody, approve_access_request
    s = env["s"]
    _extra_tables(s)
    owner = _owner_reseller(env)
    eu = _customer(env)
    req = CameraAccessRequest(camera_id=CAM, requester_id=eu.id, status="pending")
    s.add(req); s.commit()
    r = approve_access_request(req.id, ApproveBody(), db=s, current_user=owner)
    assert r["status"] == "approved"                  # req 有載入、後續寫入照常


def test_approve_missing_request_is_404(env):
    from routers.access_requests import ApproveBody, approve_access_request
    s = env["s"]
    _extra_tables(s)
    owner = _owner_reseller(env); s.commit()
    with pytest.raises(HTTPException) as e:
        approve_access_request(999, ApproveBody(), db=s, current_user=owner)
    assert e.value.status_code == 404


def test_video_share(env):
    from models import TimelapsJob
    from routers.video_share import VideoShareRequest, create_video_share
    s = env["s"]
    _extra_tables(s)
    owner = _owner_reseller(env)
    other = add_user(s, 3, "reseller")
    s.add(TimelapsJob(user_id=other.id, job_id="j1", camera_id=CAM, status="completed")); s.commit()
    r = create_video_share(VideoShareRequest(kind="camera", job_id="j1"), db=s, current_user=owner)
    assert r["url"]
