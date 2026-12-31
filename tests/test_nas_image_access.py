"""GET /cameras/nas/image：授權綁「照片所屬相機」，不是「持有任一台相機的授權」；
路徑裡的 ../、反斜線、多重編碼一律擋下。"""
import asyncio

import pytest
from fastapi import HTTPException

import routers.public_camera as pub
from routers import camera_media
from routers.camera_media import nas_image
from services import camera_backend
from tests.perm_helpers import add_user, customer_camera, guest_camera, join_platform, make_factory

SERIALS = {"SN1": 51, "SN2": 52}
CALLS: list = []


@pytest.fixture()
def db():
    s = make_factory()()
    yield s
    s.close()


def _user(db, id, role):
    u = add_user(db, id, role)
    if role == "symotus_admin":
        join_platform(db, u)
    return u


def _grant(db, camera_id, user, level="full"):
    customer_camera(db, camera_id, user, level)


class FakeRequest:
    def __init__(self, params):
        self.query_params = params


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    CALLS.clear()

    async def _tok(user):
        return "platform"
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", _tok)

    async def _serial(db, serial):
        return [SERIALS[serial]] if serial in SERIALS else []
    monkeypatch.setattr(camera_media, "resolve_serial_cameras", _serial)

    async def _stream(url, *, headers, params):
        from fastapi.responses import Response
        CALLS.append(params)
        return Response(b"img")
    monkeypatch.setattr(camera_media, "stream_image", _stream)


def _status(req, user, db):
    with pytest.raises(HTTPException) as e:
        asyncio.run(nas_image(req, current_user=user, db=db))
    return e.value.status_code


def test_grant_on_own_camera_ok(db):
    u = _user(db, 10, "end_user")
    _grant(db, 51, u, level="full")
    res = asyncio.run(nas_image(FakeRequest({"path": "/homes/firmness/SN1/2026-12-09/a.jpg"}),
                                current_user=u, db=db))
    assert res.status_code == 200


def test_grant_on_other_camera_cannot_read_this_camera(db):
    """持有 51 的授權，讀 52 的照片：404，且完全沒有打到 Camera Backend。"""
    u = _user(db, 11, "end_user")
    _grant(db, 51, u, level="full")
    assert _status(FakeRequest({"path": "/homes/firmness/SN2/2026-12-09/a.jpg"}), u, db) == 404
    assert CALLS == []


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
    _grant(db, 51, u, level="full")
    assert _status(FakeRequest({"path": path}), u, db) == 404
    assert CALLS == []


def test_unsafe_path_404_even_for_admin(db):
    admin = _user(db, 1, "symotus_admin")
    assert _status(FakeRequest({"path": "/homes/firmness/SN1/../../etc/x.jpg"}), admin, db) == 404


def test_admin_reads_any_camera_without_grant(db):
    admin = _user(db, 2, "symotus_admin")
    res = asyncio.run(nas_image(FakeRequest({"path": "/homes/firmness/SN2/2026-12-09/a.jpg"}),
                                current_user=admin, db=db))
    assert res.status_code == 200


def test_guest_reads_original_with_download_level(db):
    u = _user(db, 16, "end_user"); guest_camera(db, 51, u, "photos_stream")
    res = asyncio.run(nas_image(FakeRequest({"path": "/homes/firmness/SN1/2026-12-09/a.jpg"}), current_user=u, db=db))
    assert res.status_code == 200


def test_unknown_serial_404_for_shared_user(db):
    u = _user(db, 13, "end_user")
    _grant(db, 51, u, level="full")
    assert _status(FakeRequest({"path": "/homes/firmness/SN9/2026-12-09/a.jpg"}), u, db) == 404


def test_level_checked_against_this_cameras_grant(db):
    """51 是 full、52 是 stream_only：讀 52 的原圖要 403（不能拿 51 的 full 頂替）。"""
    u = _user(db, 14, "end_user")
    _grant(db, 51, u, level="full")
    _grant(db, 52, u, level="stream_only")
    assert _status(FakeRequest({"path": "/homes/firmness/SN2/2026-12-09/a.jpg"}), u, db) == 403


def test_only_validated_params_forwarded(db):
    u = _user(db, 15, "end_user")
    _grant(db, 51, u, level="full")
    req = FakeRequest({"path": "/homes/firmness/SN1/2026-12-09/a.jpg", "thumbnail": "true",
                       "file_path": "/homes/firmness/SN2/x.jpg", "evil": "1"})
    asyncio.run(nas_image(req, current_user=u, db=db))
    assert CALLS[-1] == {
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
    assert CALLS[-1] == {"path": "/homes/james/ipcam/10_03_40_020.jpg"}
