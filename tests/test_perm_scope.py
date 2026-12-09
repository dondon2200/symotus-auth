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
    s.gate_calls = []
    real = cameras_mod.perm_gate

    def spy(db, user, action, camera_id=None, **kw):
        s.gate_calls.append((action, camera_id))
        return real(db, user, action, camera_id, **kw)
    monkeypatch.setattr(cameras_mod, "perm_gate", spy)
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
    assert nas.gate_calls == [("view", CAM)]


def test_new_nas_image_original_allowed_for_photos_stream(nas):
    import httpx
    u = add_user(nas, 1); grant_guest(nas, CAM, u.id, "photos_stream"); nas.commit()
    with pytest.raises(httpx.ConnectError):
        _call(nas, u, path="/homes/firmness/SER7/a.jpg")
    assert nas.gate_calls == [("download", CAM)]


def test_new_nas_image_locked_camera_403(nas):
    from services.billing_v2 import invalidate_lock_cache
    u = add_user(nas, 1); grant_guest(nas, CAM, u.id, "photos_stream")
    nas.add(BillingSubscriptionV2(
        camera_id=CAM, camera_serial="SER7", customer_id=1, plan_id=1, plan_name="p",
        term="annual", cycle="annual", price=1, status="suspended",
        start_date=date(2026, 1, 1), anchor_day=1, term_start=date(2026, 1, 1)))
    nas.commit(); invalidate_lock_cache()
    try:
        with pytest.raises(HTTPException) as e:
            _call(nas, u, path="/homes/firmness/SER7/a.jpg")
    finally:
        invalidate_lock_cache()
    assert e.value.status_code == 403 and e.value.detail["code"] == "CAMERA_LOCKED"


@pytest.mark.parametrize("path", [
    "/homes/firmness/SER7/../OTHER/a.jpg",           # .. 段
    "/homes/firmness/SER7/./a.jpg",
    "/x/homes/firmness/SER7/a.jpg",                  # 前綴不在開頭
    "/homes/firmness/SER7/%2e%2e/OTHER/a.jpg",       # 編碼的 ..
    "/homes/firmness/SER7/%252e%252e/OTHER/a.jpg",   # 雙重編碼
    "/homes/firmness/SER7/%2e%2E%2fOTHER/a.jpg",     # 編碼的 ../
    "/homes/firmness/SER7/..%5cOTHER/a.jpg",         # 反斜線
    "/homes/firmness/SER%37/a.jpg",                  # 序號段含編碼
    r"/homes/firmness/SER7\..\a.jpg",
])
def test_serial_from_path_rejects_traversal(path):
    assert scope.serial_from_path(path) is None


def test_serial_from_path_accepts_encoded_filename():
    assert scope.serial_from_path("/homes/firmness/SER7/2026-01-01/a%20b.jpg") == "SER7"


def test_new_nas_image_traversal_404(nas):
    u = add_user(nas, 1); grant_guest(nas, CAM, u.id, "photos_stream"); nas.commit()
    with pytest.raises(HTTPException) as e:
        _call(nas, u, path="/homes/firmness/SER7/../OTHER/a.jpg")
    assert e.value.status_code == 404 and e.value.detail == "相機不存在"
    assert nas.gate_calls == []


def test_new_nas_image_non_serial_admin_org_allowed(nas):
    """沒有序號的相機（正式站 83 號）路徑不是 /homes/firmness/{serial}/：admin 組織可讀，不經相機閘門。"""
    import httpx
    admin_org = create_org(nas, "Symotus", "admin")
    a = add_user(nas, 1, "symotus_admin"); set_member(nas, a, admin_org, "admin.sysadmin"); nas.commit()
    with pytest.raises(httpx.ConnectError):      # 放行後才會打 Camera Backend
        _call(nas, a, path="/homes/james/ipcam/10_03_40_020.jpg")
    assert nas.gate_calls == []


def test_new_nas_image_non_serial_guest_404(nas):
    """被分享者持有別台相機的授權，也不能讀非序號版型的路徑。"""
    u = add_user(nas, 2); grant_guest(nas, CAM, u.id, "photos_stream"); nas.commit()
    with pytest.raises(HTTPException) as e:
        _call(nas, u, path="/homes/james/ipcam/10_03_40_020.jpg")
    assert e.value.status_code == 404 and e.value.detail == "相機不存在"


def test_new_nas_image_non_serial_traversal_404_even_for_admin(nas):
    admin_org = create_org(nas, "Symotus", "admin")
    a = add_user(nas, 1, "symotus_admin"); set_member(nas, a, admin_org, "admin.sysadmin"); nas.commit()
    with pytest.raises(HTTPException) as e:
        _call(nas, a, path="/homes/james/ipcam/../../etc/a.jpg")
    assert e.value.status_code == 404


# ── 快取：單飛、退避、不被空清單覆蓋 ────────────────────────────

def test_concurrent_resolve_fetches_once(s, monkeypatch):
    calls = []

    async def slow():
        calls.append(1)
        await asyncio.sleep(0.05)
        return [{"id": 21, "device_serial_id": "SERX"}]
    monkeypatch.setattr(scope, "_fetch_camera_list", slow)

    async def go():
        return await asyncio.gather(*[scope.resolve_serial(s, "SERX") for _ in range(8)])
    assert asyncio.run(go()) == [21] * 8
    assert len(calls) == 1


def test_failure_backs_off(s, monkeypatch):
    calls = []

    async def fail():
        calls.append(1)
        return None
    monkeypatch.setattr(scope, "_fetch_camera_list", fail)
    for _ in range(3):
        assert asyncio.run(scope.resolve_serial(s, "SERX")) is None
    assert len(calls) == 1                         # 退避期間不重抓
    scope._serial_cache["tried"] -= scope.SERIAL_MISS_RETRY + 1
    asyncio.run(scope.resolve_serial(s, "SERX"))
    assert len(calls) == 2


def test_empty_list_keeps_existing_cache(s, monkeypatch):
    _cams(monkeypatch, [{"id": 21, "device_serial_id": "SERX"}])
    assert asyncio.run(scope.resolve_serial(s, "SERX")) == 21
    _cams(monkeypatch, [])
    scope._serial_cache["tried"] -= scope.SERIAL_MISS_RETRY + 1
    scope._serial_cache["at"] -= scope.SERIAL_CACHE_TTL + 1     # 過期，會嘗試重抓
    assert asyncio.run(scope.resolve_serial(s, "SERX")) == 21   # 空清單沒蓋掉舊快取


def test_duplicate_serial_warns(s, monkeypatch, caplog):
    _cams(monkeypatch, [{"id": 1, "device_serial_id": "D"}, {"id": 2, "device_serial_id": "D"}])
    with caplog.at_level("WARNING"):
        assert asyncio.run(scope.resolve_serial(s, "D")) == 1
    assert "D" in caplog.text and "多台相機" in caplog.text


# ── 任務範圍（new 模式）──────────────────────────────────────

def test_new_jobs_shared_ids_need_download(s):
    ps.set_engine_mode(s, "new")
    u = add_user(s, 1)
    grant_guest(s, 7, u.id, "photos_stream")     # 可下載
    grant_guest(s, 8, u.id, "stream_only")       # 只能看
    add_access(s, 3, u, u.id, "full")            # 舊表自配對，新規則不認
    s.commit()
    assert sorted(jobs_mod._shared_camera_ids(u, s)) == [7]


# ── Task 5：平台 token（new 模式）──────────────────────────────────────────

from fastapi import HTTPException as _HTTPExc
from permissions.scope import backend_token, platform_camera_token


def test_platform_token_uses_real_admin_uid(s, monkeypatch):
    seen = {}

    async def fake(user):
        seen["email"], seen["uid"], seen["role"] = user.camera_email, user.camera_user_id, user.role
        return "tok"
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", fake)
    add_user(s, 5, "symotus_admin", camera_email="admin@timelapse.com", camera_user_id=7)
    assert asyncio.run(platform_camera_token(s)) == "tok"
    assert seen["uid"] == 7 and seen["role"] == "symotus_admin"
    assert seen["email"] == "admin@timelapse.com"


def test_platform_token_never_uid_zero(s, monkeypatch):
    seen = {}

    async def fake(user):
        seen["uid"] = user.camera_user_id
        return "tok"
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", fake)
    # 找不到平台帳號，或帳號的 camera_user_id 是 0／空：一律 fallback 1，不可送 0
    asyncio.run(platform_camera_token(s))
    assert seen["uid"] == 1
    add_user(s, 5, "symotus_admin", camera_email="admin@timelapse.com", camera_user_id=0)
    asyncio.run(platform_camera_token(s))
    assert seen["uid"] == 1


def test_platform_token_empty_raises_502(s, monkeypatch):
    async def fake(user):
        return ""
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", fake)
    with pytest.raises(_HTTPExc) as e:
        asyncio.run(platform_camera_token(s))
    assert e.value.status_code == 502


def test_backend_token_new_mode_skips_legacy_resolver(s, monkeypatch):
    ps.set_engine_mode(s, "new")

    async def fake(user):
        return "platform"
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", fake)

    async def legacy():
        raise AssertionError("new 模式不該走舊的 token 找法")
    u = add_user(s, 1)
    assert asyncio.run(backend_token(s, u, legacy, use_platform=True)) == "platform"


def test_backend_token_shadow_uses_legacy(s):
    ps.set_engine_mode(s, "shadow")

    async def legacy():
        return "old"
    assert asyncio.run(backend_token(s, add_user(s, 1), legacy, use_platform=False)) == "old"


def test_backend_token_legacy_uses_legacy(s):
    async def legacy():
        return "old"
    assert asyncio.run(backend_token(s, add_user(s, 1), legacy, use_platform=False)) == "old"


def test_new_nas_image_mode_flips_to_shadow_midway_404(nas, monkeypatch):
    """nas_image 讀到 new 之後、perm_gate 再讀時退回 shadow：不可用平台 token 轉發，回 404。"""
    u = add_user(nas, 1); grant_guest(nas, CAM, u.id, "stream_only"); nas.commit()
    modes = iter(["new", "shadow"])
    monkeypatch.setattr(ps, "get_engine_mode", lambda: next(modes, "shadow"))

    async def boom(*a, **k):
        raise AssertionError("不應取得平台 token")
    monkeypatch.setattr(cameras_mod, "platform_camera_token", boom)
    with pytest.raises(HTTPException) as e:
        _call(nas, u, path="/homes/firmness/SER7/a.jpg")
    assert e.value.status_code == 404 and e.value.detail == "相機不存在"
