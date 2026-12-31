"""換過機的相機：照片清單、單張照片、打包下載都要含舊機照片，且不混到別台相機的照片。"""
import asyncio
import io
import json
import time
import zipfile

import httpx
import pytest
from fastapi import HTTPException

import permissions.scope as scope
import routers.public_camera as public_mod
from routers import camera_media
from services import camera_backend, camera_photos
from tests.perm_helpers import add_user, guest_camera, join_platform, make_factory

OLD, NEW = "SN26", "SN19"          # 74 的舊機、新機；SN26 七月也在 37 用過


def _photo(serial, day, hms):
    path = f"/homes/firmness/{serial}/{day}/{day.replace('-', '_')}_{hms}_000.jpg"
    return {"name": path.rsplit("/", 1)[1], "path": path, "taken_at": f"{day}T{hms.replace('_', ':')}+08:00",
            "image_url": f"/api/camera/nas/image?path={path}&thumbnail=true&exp=9&sig=s{hms}"}


JULY_37 = _photo(OLD, "2026-07-16", "12_10_00")
DEC_74 = [_photo(OLD, "2026-12-30", "19_00_00"), _photo(OLD, "2026-12-30", "18_00_00"), _photo(OLD, "2026-12-29", "08_00_00")]
PHOTOS = {74: DEC_74, 37: [JULY_37]}
CAMERAS = [
    {"id": 74, "device_serial_id": NEW, "serial_history": [{"serial": OLD}, {"serial": NEW}]},
    {"id": 37, "device_serial_id": "SN20", "serial_history": [{"serial": OLD}, {"serial": "SN20"}]},
]


@pytest.fixture()
def backend(monkeypatch):
    """假的 Camera Backend；state 可改成故障。"""
    state = {"calls": [], "down": False, "status": 200}

    def handler(req: httpx.Request):
        state["calls"].append(req.url)
        if state["down"]:
            raise httpx.ConnectError("down")
        parts, q = req.url.path.split("/"), req.url.params
        if req.url.path.endswith("/photos"):
            if state["status"] != 200:
                return httpx.Response(state["status"], json={"detail": "x"})
            rows = [f for f in PHOTOS.get(int(parts[3]), [])
                    if q.get("start_date", "") <= f["taken_at"][:10] <= q.get("end_date", "9")]
            days = sorted({f["taken_at"][:10] for f in rows}, reverse=True)
            off, lim = int(q["offset"]), int(q["limit"])
            return httpx.Response(200, json={"success": True, "data": {
                "days": [{"date": d, "count": sum(f["taken_at"][:10] == d for f in rows)} for d in days],
                "files": rows[off:off + lim], "total": len(rows)}})
        assert req.url.path == "/api/camera/nas/image"
        return httpx.Response(200, content=q["path"].encode()) if q.get("sig") else httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda *a, **k: real(transport=httpx.MockTransport(handler)))

    async def tok(*a, **k):
        return "tok"
    monkeypatch.setattr(camera_backend, "get_camera_backend_token", tok)

    async def cams():
        return CAMERAS
    monkeypatch.setattr(scope, "_fetch_camera_list", cams)
    scope.invalidate_serial_cache(); camera_photos.clear_cache()
    yield state
    scope.invalidate_serial_cache(); camera_photos.clear_cache()


@pytest.fixture()
def db():
    s = make_factory()()
    yield s
    s.close()


def _list(**params):
    r = asyncio.run(camera_media.list_nas_images_backend("tok", "74", params))
    return r.status_code, json.loads(r.body)


def test_換機後清單含舊機照片_格式與舊版相容(backend):
    status, d = _list(limit="1", offset="0")
    assert status == 200 and d["data"]["total"] == 3 and d["data"]["returned"] == 1
    assert d["debug"]["date_folders_found"] == ["2026-12-30", "2026-12-29"]
    assert d["data"]["files"][0]["date"] == "2026-12-30"
    assert "sig=" in d["data"]["files"][0]["image_url"]


def test_日期範圍只取日期部分_單頁上限_500(backend):
    _, d = _list(limit="900", start_time="2026-12-29T00:00:00", end_time="2026-12-29T23:59:59")
    assert d["data"]["total"] == 1
    q = backend["calls"][-1].params
    assert (q["start_date"], q["end_date"], q["limit"]) == ("2026-12-29", "2026-12-29", "500")


def test_起訖顛倒回空清單(backend):
    assert _list(start_time="2026-12-30", end_time="2026-12-01")[1]["data"]["total"] == 0
    assert backend["calls"] == []


def test_讀不到照片時回錯誤_不回_0_張(backend):
    backend["status"] = 503
    assert _list()[0] == 503
    backend["down"] = True
    with pytest.raises(HTTPException) as e:
        _list()
    assert e.value.status_code == 503


class Req:
    def __init__(self, **q): self.query_params = q


def _open(db, user, monkeypatch, path):
    sent = []

    async def stream(url, *, headers, params):
        sent.append(params)
    monkeypatch.setattr(camera_media, "stream_image", stream)
    asyncio.run(camera_media.nas_image(Req(path=path), current_user=user, db=db))
    return sent[0]


def test_舊機照片依拍攝當時所屬的相機判斷權限(backend, db, monkeypatch):
    u = add_user(db, 11); guest_camera(db, 74, u, "photos_stream")
    assert _open(db, u, monkeypatch, DEC_74[0]["path"])["sig"] == "s19_00_00"
    # 同一台機器在相機 37 拍的照片，只有相機 74 授權的人不能看
    with pytest.raises(HTTPException) as e:
        _open(db, u, monkeypatch, JULY_37["path"])
    assert e.value.status_code == 404
    v = add_user(db, 12); guest_camera(db, 37, v, "photos_stream")
    assert _open(db, v, monkeypatch, JULY_37["path"])["path"] == JULY_37["path"]
    with pytest.raises(HTTPException):
        _open(db, v, monkeypatch, DEC_74[0]["path"])


def test_平台管理員可以開舊機照片(backend, db, monkeypatch):
    a = add_user(db, 1, "symotus_admin"); join_platform(db, a)
    assert _open(db, a, monkeypatch, DEC_74[0]["path"])["path"] == DEC_74[0]["path"]


def test_同一天多張同時開只查一次清單_沒有的照片不會一直重抓(backend):
    async def run():
        return await asyncio.gather(*[camera_photos.find_photo("tok", 74, DEC_74[i % 2]["path"]) for i in range(20)])
    assert all(asyncio.run(run())) and len(backend["calls"]) == 1
    assert asyncio.run(camera_photos.find_photo("tok", 74, DEC_74[0]["path"].replace("19_00", "19_05"))) is None
    assert len(backend["calls"]) == 1


def test_單日超過一頁會翻完(backend, monkeypatch):
    monkeypatch.setattr(camera_photos, "PAGE_MAX", 1)
    assert asyncio.run(camera_photos.find_photo("tok", 74, DEC_74[1]["path"]))


def test_公開連結只放行自己相機的照片(backend, monkeypatch):
    class Inv: camera_id = 74
    async def cam(token, db): return Inv(), "tok"
    async def stream(url, *, headers, params):
        from fastapi.responses import Response
        return Response(b"x")
    monkeypatch.setattr(public_mod, "_get_public_cam", cam)
    monkeypatch.setattr(public_mod, "stream_image", stream)

    class Db:
        def close(self): pass
    assert asyncio.run(public_mod.get_public_nas_image("t", Req(path=DEC_74[0]["path"]), db=Db())).status_code == 200
    with pytest.raises(HTTPException) as e:
        asyncio.run(public_mod.get_public_nas_image("t", Req(path=JULY_37["path"]), db=Db()))
    assert e.value.status_code == 403


def test_打包下載含舊機照片(backend, db):
    u = add_user(db, 11); guest_camera(db, 74, u, "photos_stream")
    exp = int(time.time()) + 60
    sig = public_mod.photo_archive_sig(74, 11, "2026-12-29", "2026-12-31", exp)

    async def run():
        r = await public_mod.download_photo_archive(74, "2026-12-29", "2026-12-31", 11, exp, sig, db)
        return r, b"".join([c async for c in r.body_iterator])
    r, body = asyncio.run(run())
    names = zipfile.ZipFile(io.BytesIO(body)).namelist()
    assert len(names) == 3 and all(n.endswith(".jpg") for n in names)
    assert "photos_camera74_" in r.headers["content-disposition"]


@pytest.mark.parametrize("status,code", [(404, "ARCHIVE_NO_SERIAL"), (503, "ARCHIVE_UNAVAILABLE")])
def test_打包前先擋讀不到的情況(backend, status, code):
    backend["status"] = status
    with pytest.raises(HTTPException) as e:
        asyncio.run(camera_media.check_archive_camera("tok", 74, "2026-12-30"))
    assert e.value.status_code == status and e.value.detail["code"] == code
