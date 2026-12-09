"""2026-12-09 hotfix：legacy／shadow 的 GET /cameras/nas/image 授權要綁「照片所屬相機」。

舊寫法只檢查使用者是否持有任一筆可視授權，再用 granter／admin token 轉發原始 path，
等於持有任一台相機的授權就能讀任意 NAS 路徑（含 ../ 跳到別的目錄）。"""
import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base, User, CameraAccess, RolePolicy, FeaturePolicy, BillingSubscriptionV2
import routers.cameras as cameras_mod
import routers.public_camera as pub
from routers.cameras import nas_image
from policies import invalidate_cache
import permissions.settings as perm_settings

SERIALS = {"SN1": 51, "SN2": 52}


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[User.__table__, CameraAccess.__table__, RolePolicy.__table__,
                                           FeaturePolicy.__table__, BillingSubscriptionV2.__table__])
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _user(db, id, role):
    u = User(id=id, username=f"u{id}", email=f"u{id}@x.com", role=role)
    db.add(u)
    db.commit()
    return u


def _grant(db, camera_id, user_id, granted_by, level="full"):
    db.add(CameraAccess(camera_id=camera_id, user_id=user_id, granted_by=granted_by,
                        permission_level=level, invitation_id=0))
    db.commit()


class FakeRequest:
    def __init__(self, params):
        self.query_params = params


class FakeResp:
    status_code = 200
    content = b"img"
    headers = {"content-type": "image/jpeg"}


class CapturingClient:
    calls: list = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None, **k):
        CapturingClient.calls.append({"url": url, "headers": headers, "params": params})
        return FakeResp()


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    invalidate_cache()
    monkeypatch.setattr(perm_settings, "get_engine_mode", lambda: "shadow")

    async def _no_own_token(user):
        return ""
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", _no_own_token)

    async def _admin_token(user_id: int = 0):
        return "admin-token"
    monkeypatch.setattr(cameras_mod, "_get_admin_camera_token", _admin_token)

    async def _serial(db, serial):
        return SERIALS.get(serial)
    monkeypatch.setattr(cameras_mod, "resolve_serial", _serial)
    monkeypatch.setattr(cameras_mod.httpx, "AsyncClient", CapturingClient)
    CapturingClient.calls = []
    yield


def _status(req, user, db):
    with pytest.raises(HTTPException) as e:
        asyncio.run(nas_image(req, current_user=user, db=db))
    return e.value.status_code


def test_grant_on_own_camera_ok(db):
    u = _user(db, 10, "end_user")
    _grant(db, 51, u.id, granted_by=99, level="full")
    res = asyncio.run(nas_image(FakeRequest({"path": "/homes/firmness/SN1/2026-12-09/a.jpg"}),
                                current_user=u, db=db))
    assert res.status_code == 200


def test_grant_on_other_camera_cannot_read_this_camera(db):
    """持有 51 的授權，讀 52 的照片：404，且完全沒有打到 Camera Backend。"""
    u = _user(db, 11, "end_user")
    _grant(db, 51, u.id, granted_by=99, level="full")
    assert _status(FakeRequest({"path": "/homes/firmness/SN2/2026-12-09/a.jpg"}), u, db) == 404
    assert CapturingClient.calls == []


@pytest.mark.parametrize("path", [
    "/homes/firmness/SN1/../SN2/2026-12-09/a.jpg",
    "/homes/firmness/SN1/%2e%2e/SN2/a.jpg",
    "/homes/firmness/SN1/%252e%252e/SN2/a.jpg",
    r"/homes/firmness/SN1/..\SN2\a.jpg",
    "/homes/james/ipcam/a.jpg",      # 非序號版型：被分享者對不到相機
    "homes/firmness/SN1/a.jpg",
    "",
])
def test_unsafe_or_foreign_path_404(db, path):
    u = _user(db, 12, "end_user")
    _grant(db, 51, u.id, granted_by=99, level="full")
    assert _status(FakeRequest({"path": path}), u, db) == 404
    assert CapturingClient.calls == []


def test_unsafe_path_404_even_for_admin(db):
    admin = _user(db, 1, "symotus_admin")
    assert _status(FakeRequest({"path": "/homes/firmness/SN1/../../etc/x.jpg"}), admin, db) == 404


def test_admin_reads_any_camera_without_grant(db):
    admin = _user(db, 2, "symotus_admin")
    res = asyncio.run(nas_image(FakeRequest({"path": "/homes/firmness/SN2/2026-12-09/a.jpg"}),
                                current_user=admin, db=db))
    assert res.status_code == 200


def test_unknown_serial_404_for_shared_user(db):
    u = _user(db, 13, "end_user")
    _grant(db, 51, u.id, granted_by=99, level="full")
    assert _status(FakeRequest({"path": "/homes/firmness/SN9/2026-12-09/a.jpg"}), u, db) == 404


def test_level_checked_against_this_cameras_grant(db):
    """51 是 full、52 是 stream_only：讀 52 的原圖要 403（不能拿 51 的 full 頂替）。"""
    u = _user(db, 14, "end_user")
    _grant(db, 51, u.id, granted_by=99, level="full")
    _grant(db, 52, u.id, granted_by=99, level="stream_only")
    assert _status(FakeRequest({"path": "/homes/firmness/SN2/2026-12-09/a.jpg"}), u, db) == 403


def test_only_validated_params_forwarded(db):
    u = _user(db, 15, "end_user")
    _grant(db, 51, u.id, granted_by=99, level="full")
    req = FakeRequest({"path": "/homes/firmness/SN1/2026-12-09/a.jpg", "thumbnail": "true",
                       "file_path": "/homes/firmness/SN2/x.jpg", "evil": "1"})
    asyncio.run(nas_image(req, current_user=u, db=db))
    assert CapturingClient.calls[-1]["params"] == {
        "path": "/homes/firmness/SN1/2026-12-09/a.jpg", "thumbnail": "true"}


def test_public_image_rejects_encoded_traversal(monkeypatch):
    class Inv:
        camera_id = 7

    async def fake_get_public_cam(token, db):
        return Inv(), "granter-tok"
    monkeypatch.setattr(pub, "_get_public_cam", fake_get_public_cam)
    with pytest.raises(HTTPException) as e:
        asyncio.run(pub.get_public_nas_image(
            "tok", FakeRequest({"path": "/homes/firmness/SN1/%2e%2e/SN2/a.jpg"}), db=None))
    assert e.value.status_code == 403


def test_admin_reads_non_serial_layout(db):
    """沒有序號的相機（正式站 83 號）路徑不是 /homes/firmness/{serial}/：admin 仍可讀。"""
    admin = _user(db, 3, "symotus_admin")
    res = asyncio.run(nas_image(FakeRequest({"path": "/homes/james/ipcam/10_03_40_020.jpg"}),
                                current_user=admin, db=db))
    assert res.status_code == 200
    assert CapturingClient.calls[-1]["params"] == {"path": "/homes/james/ipcam/10_03_40_020.jpg"}
