"""可見範圍與序號反查（子專案 3 Task 4）：new 模式用新規則，legacy／shadow 維持 camera_access。"""
import asyncio
from datetime import date

import pytest
from fastapi import HTTPException

import permissions.scope as scope
import permissions.settings as ps
import routers.cameras as cameras_mod
import routers.jobs as jobs_mod
from models import BillingSubscriptionV2
from permissions.scope import allowed_camera_ids, serial_to_camera_id
from permissions.writes import create_org, set_member, grant_guest
from tests.perm_helpers import make_factory, add_user, add_access

CAM = 7


@pytest.fixture()
def s(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    ps.invalidate()
    scope.invalidate_serial_cache()
    s = factory(); yield s; s.close(); ps.invalidate(); scope.invalidate_serial_cache()


def test_legacy_uses_camera_access(s):
    u = add_user(s, 1, "end_user"); add_access(s, 3, u, 99, "full")
    assert allowed_camera_ids(s, u) == [3]


def test_shadow_uses_camera_access(s):
    ps.set_engine_mode(s, "shadow")
    u = add_user(s, 1, "end_user"); add_access(s, 3, u, 99, "full")
    grant_guest(s, CAM, u.id, "stream_only"); s.commit()
    assert allowed_camera_ids(s, u) == [3]


def test_legacy_admin_unrestricted(s):
    assert allowed_camera_ids(s, add_user(s, 1, "symotus_admin")) is None


def test_new_uses_visible_camera_ids(s):
    ps.set_engine_mode(s, "new")
    u = add_user(s, 1, "end_user"); add_access(s, 3, u, 99, "full")   # 舊表有 3
    grant_guest(s, CAM, u.id, "stream_only"); s.commit()               # 新表只有 7
    assert sorted(allowed_camera_ids(s, u)) == [CAM]


def test_new_platform_is_unrestricted(s):
    ps.set_engine_mode(s, "new")
    admin_org = create_org(s, "Symotus", "admin")
    a = add_user(s, 1, "symotus_admin"); set_member(s, a, admin_org, "admin.sysadmin"); s.commit()
    assert allowed_camera_ids(s, a) is None


def test_get_allowed_camera_ids_delegates(s):
    ps.set_engine_mode(s, "new")
    u = add_user(s, 1, "end_user"); add_access(s, 3, u, 99, "full")
    grant_guest(s, CAM, u.id, "stream_only"); s.commit()
    assert cameras_mod.get_allowed_camera_ids(u, s) == [CAM]


# ── 序號 → 相機 ──────────────────────────────────────────────

def _cams(monkeypatch, cams, calls=None):
    async def fake():
        if calls is not None:
            calls.append(1)
        return cams
    monkeypatch.setattr(scope, "_fetch_camera_list", fake)


def test_serial_from_subscription(s):
    s.add(BillingSubscriptionV2(
        camera_id=11, camera_serial="SER11", customer_id=1, plan_id=1, plan_name="p",
        term="annual", cycle="annual", price=1, status="active",
        start_date=date(2026, 1, 1), anchor_day=1, term_start=date(2026, 1, 1)))
    s.commit()
    assert serial_to_camera_id(s, "SER11") == 11
    assert serial_to_camera_id(s, "NOPE") is None


def test_serial_from_backend_list_cached(s, monkeypatch):
    calls = []
    _cams(monkeypatch, [{"id": 21, "device_serial_id": "SERX"}], calls)
    assert asyncio.run(scope.resolve_serial(s, "SERX")) == 21
    assert asyncio.run(scope.resolve_serial(s, "SERX")) == 21
    assert len(calls) == 1                       # 第二次走快取
    assert serial_to_camera_id(s, "SERX") == 21


def test_serial_unknown_returns_none(s, monkeypatch):
    _cams(monkeypatch, [{"id": 21, "device_serial_id": "SERX"}])
    assert asyncio.run(scope.resolve_serial(s, "ZZZ")) is None


def test_serial_from_path():
    assert scope.serial_from_path("/homes/firmness/SER1/2026-09-01/a.jpg") == "SER1"
    assert scope.serial_from_path("") is None


# ── /nas/image（new 模式）────────────────────────────────────

class _Req:
    def __init__(self, **q):
        self.query_params = q


class _NoNetwork:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def _boom(self, *a, **k):
        import httpx
        raise httpx.ConnectError("測試用")

    get = post = _boom


@pytest.fixture()
def nas(s, monkeypatch):
    async def tok(*a, **k):
        return "tok"
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", tok)
    monkeypatch.setattr(cameras_mod, "_get_admin_camera_token", tok)
    monkeypatch.setattr(cameras_mod.httpx, "AsyncClient", _NoNetwork)
    _cams(monkeypatch, [{"id": CAM, "device_serial_id": "SER7"}])
    ps.set_engine_mode(s, "new")
    return s


def _call(s, user, **q):
    return asyncio.run(cameras_mod.nas_image(_Req(**q), current_user=user, db=s))


def test_new_nas_image_unknown_serial_404(nas):
    u = add_user(nas, 1)
    with pytest.raises(HTTPException) as e:
        _call(nas, u, path="/homes/firmness/NOPE/a.jpg")
    assert e.value.status_code == 404 and e.value.detail == "相機不存在"


def test_new_nas_image_no_relation_404(nas):
    u = add_user(nas, 1)
    with pytest.raises(HTTPException) as e:
        _call(nas, u, path="/homes/firmness/SER7/a.jpg")
    assert e.value.status_code == 404


def test_new_nas_image_original_denied_for_stream_only(nas):
    u = add_user(nas, 1); grant_guest(nas, CAM, u.id, "stream_only"); nas.commit()
    with pytest.raises(HTTPException) as e:
        _call(nas, u, path="/homes/firmness/SER7/a.jpg")
    assert e.value.status_code == 403


def test_new_nas_image_thumbnail_allowed_for_stream_only(nas):
    import httpx
    u = add_user(nas, 1); grant_guest(nas, CAM, u.id, "stream_only"); nas.commit()
    with pytest.raises(httpx.ConnectError):      # 過了閘門才會打 Camera Backend
        _call(nas, u, path="/homes/firmness/SER7/a.jpg", thumbnail="1")


def test_new_nas_image_original_allowed_for_photos_stream(nas):
    import httpx
    u = add_user(nas, 1); grant_guest(nas, CAM, u.id, "photos_stream"); nas.commit()
    with pytest.raises(httpx.ConnectError):
        _call(nas, u, path="/homes/firmness/SER7/a.jpg")


# ── 任務範圍（new 模式）──────────────────────────────────────

def test_new_jobs_shared_ids_need_download(s):
    ps.set_engine_mode(s, "new")
    u = add_user(s, 1)
    grant_guest(s, 7, u.id, "photos_stream")     # 可下載
    grant_guest(s, 8, u.id, "stream_only")       # 只能看
    add_access(s, 3, u, u.id, "full")            # 舊表自配對，新規則不認
    s.commit()
    assert sorted(jobs_mod._shared_camera_ids(u, s)) == [7]
