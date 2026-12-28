"""開機通知開關：使用者自己的端點與後台代開。"""
import asyncio

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from auth import create_access_token
from database import get_db
from models import AuditLog, CameraNotifyPref, UserLineAccount
from routers import camera_notify as cn
from routers.admin import router as admin_router
from tests.perm_helpers import add_user, guest_camera, join_platform, make_factory

CAM = 7


@pytest.fixture()
def s(monkeypatch):
    s = make_factory()()
    UserLineAccount.__table__.create(s.get_bind(), checkfirst=True)

    async def follows(_):
        return True
    monkeypatch.setattr(cn, "_is_following_oa_any", follows)
    yield s
    s.close()


def _line_user(s, id, role="end_user"):
    u = add_user(s, id, role)
    s.add(UserLineAccount(user_id=u.id, line_user_id=f"L{id}")); s.commit()
    return u


def _on(s):
    s.expire_all()
    return {(p.user_id, p.camera_id): p.enabled for p in s.query(CameraNotifyPref)}


def test_subscribe_and_unsubscribe(s):
    u = _line_user(s, 1); guest_camera(s, CAM, u, "stream_only")
    assert asyncio.run(cn.subscribe_online_notification(CAM, current_user=u, db=s))["subscribed"] is True
    assert _on(s) == {(1, CAM): True}
    assert cn.get_notify_status(CAM, current_user=u, db=s)["subscribed"] is True
    cn.unsubscribe_online_notification(CAM, current_user=u, db=s)
    assert _on(s) == {(1, CAM): False}


def test_stranger_cannot_touch_prefs(s):
    """對看不到的相機開或關通知都要擋下，而且不留下任何列。"""
    u = _line_user(s, 1, "reseller")
    for fn, code in ((cn.subscribe_online_notification, 404), (cn.unsubscribe_online_notification, 403)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(fn(CAM, current_user=u, db=s))
        assert e.value.status_code == code
    assert _on(s) == {}


def test_bulk_only_touches_visible_cameras(s):
    u = _line_user(s, 1); guest_camera(s, CAM, u)
    r = asyncio.run(cn.notify_bulk({"subscribe": True, "camera_ids": [CAM, 99]}, current_user=u, db=s))
    assert r["subscribed"] == [CAM] and _on(s) == {(1, CAM): True}


def test_settings_hide_cameras_no_longer_visible(s):
    from permissions.writes import active_guest_grant, revoke_guest
    u = _line_user(s, 1); guest_camera(s, CAM, u); guest_camera(s, 8, u)
    asyncio.run(cn.notify_bulk({"subscribe": True, "camera_ids": [CAM, 8]}, current_user=u, db=s))
    revoke_guest(s, active_guest_grant(s, 8, u.id), "test"); s.commit()
    assert cn.notify_settings(current_user=u, db=s)["subscribed"] == [CAM]


# ── 後台：/admin/notify-prefs ──

@pytest.fixture()
def c(s):
    app = FastAPI(); app.include_router(admin_router)
    app.dependency_overrides[get_db] = lambda: s
    with TestClient(app) as client:
        yield client


def _hdr(s, u):
    return {"Authorization": f"Bearer {create_access_token(u, s)}"}


def test_admin_sets_and_lists_prefs(s, c):
    admin = add_user(s, 9, "symotus_admin"); join_platform(s, admin)
    u = _line_user(s, 1); guest_camera(s, CAM, u)
    r = c.put("/admin/notify-prefs", json={"user_id": 1, "camera_id": CAM, "enabled": True}, headers=_hdr(s, admin))
    assert r.status_code == 200, r.text
    assert c.get("/admin/notify-prefs", headers=_hdr(s, admin)).json() == [
        {"user_id": 1, "camera_id": CAM, "enabled": True}]
    assert s.query(AuditLog).filter_by(action="notify_pref").one().target_id == 1


def test_admin_cannot_enable_for_invisible_camera(s, c):
    admin = add_user(s, 9, "symotus_admin"); join_platform(s, admin)
    _line_user(s, 1)
    body = {"user_id": 1, "camera_id": CAM, "enabled": True}
    assert c.put("/admin/notify-prefs", json=body, headers=_hdr(s, admin)).status_code == 400
    assert c.put("/admin/notify-prefs", json={**body, "user_id": 404}, headers=_hdr(s, admin)).status_code == 404
    assert _on(s) == {}


def test_notify_prefs_admin_only(s, c):
    u = add_user(s, 2, "reseller")
    assert c.get("/admin/notify-prefs", headers=_hdr(s, u)).status_code == 403
    assert c.put("/admin/notify-prefs", json={"user_id": 2, "camera_id": CAM, "enabled": True},
                 headers=_hdr(s, u)).status_code == 403
