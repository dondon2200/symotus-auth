"""timer-status／projects 用平台 token 取全量，回應前必須依可見範圍過濾，否則會洩漏別家的相機與專案；
DELETE project 要檢查專案歸屬。

Camera Backend 的 GET /api/projects 不含相機清單，過濾與歸屬判斷用 GET /api/cameras
每台相機的 project_id 反查（_admin_camera_project_map）。
"""
import asyncio
import json

import pytest
from fastapi import HTTPException

from routers.camera_projects import create_project, delete_project, get_timer_status, list_projects
from services import camera_backend
from tests.perm_helpers import add_user, guest_camera, join_platform, make_factory, own_camera


@pytest.fixture()
def db():
    s = make_factory()()
    yield s
    s.close()


def _user(db, id, role, **kw):
    u = add_user(db, id, role, **kw)
    if role == "symotus_admin":
        join_platform(db, u)
    return u


# ── fake httpx ───────────────────────────────────────────────────────────────

class FakeResp:
    """`json()` 每次回傳新複製的 dict——路由端會就地修改回應（過濾 cameras/projects），
    若直接回傳同一個物件參考，會像真實 httpx 一樣被覆寫，汙染其他測試用的共用 payload。"""
    def __init__(self, status_code=200, json_data=None):
        self._json = json_data if json_data is not None else {}
        self.status_code = status_code
        self.content = json.dumps(self._json).encode()
        self.text = str(self._json)

    def json(self):
        return json.loads(json.dumps(self._json))


TIMER_STATUS_PAYLOAD = {
    "server_time": "2026-08-31T00:00:00+08:00",
    "total": 2,
    "cameras": [
        {"camera_id": 7, "name": "cam7", "online_status": True, "has_timer": True, "current_state": "on"},
        {"camera_id": 99, "name": "cam99", "online_status": False, "has_timer": True, "current_state": "off"},
    ],
}

PROJECTS_PAYLOAD = {
    "projects": [
        {"id": 1, "name": "P1", "owner_id": 1},
        {"id": 2, "name": "P2", "owner_id": 1},
    ],
    "total": 2,
}

# 相機 7 屬 project 1，相機 99 屬 project 2（供 _admin_camera_project_map 反查）
CAMERAS_PAYLOAD = {
    "cameras": [
        {"id": 7, "project_id": 1},
        {"id": 99, "project_id": 2},
    ],
    "total": 2,
}


class FakeAsyncClient:
    """依 URL 分流回應；delete_status 供 DELETE 測試調整。"""
    delete_status = 200
    delete_calls: list = []
    token_uids: list = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        if url.endswith("/api/cameras/timer-status"):
            return FakeResp(200, TIMER_STATUS_PAYLOAD)
        if url.endswith("/api/projects"):
            return FakeResp(200, PROJECTS_PAYLOAD)
        if url.endswith("/api/cameras"):
            return FakeResp(200, CAMERAS_PAYLOAD)
        return FakeResp(404, {})

    async def delete(self, url, headers=None):
        FakeAsyncClient.delete_calls.append(url)
        return FakeResp(FakeAsyncClient.delete_status, {"success": True})

    async def post(self, url, headers=None, content=None):
        return FakeResp(201, {"id": 3})


@pytest.fixture(autouse=True)
def patch_httpx(monkeypatch):
    monkeypatch.setattr(camera_backend.httpx, "AsyncClient", FakeAsyncClient)
    FakeAsyncClient.delete_status = 200
    FakeAsyncClient.delete_calls = []

    async def fake_token(user):
        FakeAsyncClient.token_uids.append(user.camera_user_id)
        return "platform"
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", fake_token)
    FakeAsyncClient.token_uids = []
    yield


# ── timer-status ────────────────────────────────────────────────────────────

def test_timer_status_reseller_sees_own_only(db):
    reseller = _user(db, 10, "reseller")
    own_camera(db, 7, reseller)
    result = asyncio.run(get_timer_status(current_user=reseller, db=db))
    ids = {c["camera_id"] for c in result["cameras"]}
    assert ids == {7}
    assert result["total"] == 1


def test_timer_status_admin_not_filtered(db):
    admin = _user(db, 1, "symotus_admin")
    result = asyncio.run(get_timer_status(current_user=admin, db=db))
    ids = {c["camera_id"] for c in result["cameras"]}
    assert ids == {7, 99}
    assert result["total"] == 2


# ── projects list ────────────────────────────────────────────────────────────

def test_projects_list_reseller_sees_own_only(db):
    reseller = _user(db, 11, "reseller")
    own_camera(db, 7, reseller)  # 相機 7 屬 project 1
    result = asyncio.run(list_projects(current_user=reseller, db=db))
    ids = {p["id"] for p in result["projects"]}
    assert ids == {1}
    assert result["total"] == 1


def test_projects_list_admin_not_filtered(db):
    admin = _user(db, 2, "symotus_admin")
    result = asyncio.run(list_projects(current_user=admin, db=db))
    ids = {p["id"] for p in result["projects"]}
    assert ids == {1, 2}


# ── delete project ───────────────────────────────────────────────────────────

def test_delete_project_reseller_without_camera_in_project_403(db):
    reseller = _user(db, 12, "reseller")
    own_camera(db, 7, reseller)  # 只有 project 1 的相機
    with pytest.raises(HTTPException) as e:
        asyncio.run(delete_project(2, current_user=reseller, db=db))  # 嘗試刪 project 2
    assert e.value.status_code == 403
    assert not FakeAsyncClient.delete_calls  # 未曾真的打到 CB


def test_delete_project_reseller_with_camera_in_project_succeeds(db):
    reseller = _user(db, 13, "reseller")
    own_camera(db, 99, reseller)  # project 2 的相機
    result = asyncio.run(delete_project(2, current_user=reseller, db=db))
    assert result.status_code == 200
    assert FakeAsyncClient.delete_calls  # 有打到 CB


def test_delete_project_reseller_without_any_grant_403(db):
    reseller = _user(db, 14, "reseller")
    with pytest.raises(HTTPException) as e:
        asyncio.run(delete_project(1, current_user=reseller, db=db))
    assert e.value.status_code == 403


def test_delete_project_admin_unaffected(db):
    admin = _user(db, 3, "symotus_admin")
    result = asyncio.run(delete_project(1, current_user=admin, db=db))
    assert result.status_code == 200


def test_delete_project_uses_real_camera_user_id(db):
    """camera-delete-backend-500 雷區：project DELETE 是寫入操作，
    不可用假造 user_id=0 的 token；必須查 admin@timelapse.com 的真實 camera_user_id。"""
    reseller = _user(db, 15, "reseller")
    own_camera(db, 99, reseller)  # project 2 的相機
    _user(db, 4, "symotus_admin", camera_email="admin@timelapse.com", camera_user_id=7)

    result = asyncio.run(delete_project(2, current_user=reseller, db=db))
    assert result.status_code == 200
    assert FakeAsyncClient.token_uids[-1] == 7


def test_delete_project_defaults_to_one_without_seeded_row(db):
    """DB 裡找不到 admin@timelapse.com（或其 camera_user_id 未設）時 fallback 到 1，
    仍不可退回 0。"""
    reseller = _user(db, 16, "reseller")
    own_camera(db, 99, reseller)
    # 刻意不建立 admin@timelapse.com 這筆 User

    result = asyncio.run(delete_project(2, current_user=reseller, db=db))
    assert result.status_code == 200
    assert FakeAsyncClient.token_uids[-1] == 1


# ── 邊角：allowed_ids=[]（reseller 無任何 grant）───────────────────────────────

def test_timer_status_reseller_no_grants_returns_empty(db):
    reseller = _user(db, 17, "reseller")
    result = asyncio.run(get_timer_status(current_user=reseller, db=db))
    assert result["cameras"] == []
    assert result["total"] == 0


def test_projects_list_reseller_no_grants_returns_empty(db):
    reseller = _user(db, 18, "reseller")
    result = asyncio.run(list_projects(current_user=reseller, db=db))
    assert result["projects"] == []
    assert result["total"] == 0


class _Req:
    async def body(self):
        return b"{}"


def test_project_create_and_delete_need_settings_on_some_camera(db):
    """只能看的人不能建立或刪除專案。"""
    guest = _user(db, 20, "end_user"); guest_camera(db, 7, guest)
    for coro in (create_project(_Req(), current_user=guest, db=db), delete_project(1, current_user=guest, db=db)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(coro)
        assert e.value.status_code == 403
    reseller = _user(db, 21, "reseller"); own_camera(db, 7, reseller)
    assert asyncio.run(create_project(_Req(), current_user=reseller, db=db)).status_code == 201
