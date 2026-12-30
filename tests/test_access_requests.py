"""相機存取權限請求（2026-11-23）：查詢、送出、核准、拒絕與可見範圍。"""
import asyncio
from datetime import date

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from models import (AuditLog, BillingPlanV2, BillingSubscriptionV2, CameraAccessRequest, CameraGrant,
                    GuestGrant, User, UserLineAccount)
from permissions.writes import active_grant, ensure_org
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import add_user, customer_camera, guest_camera, make_factory, own_camera
from routers import access_requests as ar
from services import access_request_notifier as notifier

CAMERAS = [
    {"id": 7, "name": "北屯工地 A 棟", "ip_address": "192.168.108.1", "port": 8181, "device_serial_id": "2025061200099"},
    {"id": 8, "name": "埔心公宅", "ip_address": "192.168.109.1", "port": 8181, "device_serial_id": None},
]


@pytest.fixture()
def db(monkeypatch):
    s = make_factory()()
    for t in (CameraAccessRequest.__table__, UserLineAccount.__table__):
        t.create(s.get_bind(), checkfirst=True)

    async def _cams():
        return CAMERAS
    monkeypatch.setattr(ar, "_all_cameras", _cams)
    monkeypatch.setattr(ar, "assert_camera_unlocked", lambda *a, **k: None)
    monkeypatch.setattr(ar, "_rate_limit", lambda *a, **k: None)
    yield s
    s.close()
    invalidate_lock_cache()   # 鎖定狀態有 10 秒程序內快取，測試之間不能互相滲透


def _user(db, uid, role="end_user"):
    u = add_user(db, uid, role); ensure_org(db, u); db.commit()
    return u


def _req():
    return Request({"type": "http", "headers": [], "client": ("1.2.3.4", 1)})


def _run(coro):
    return asyncio.run(coro)


def _lookup(db, user, **kw):
    return _run(ar.lookup_camera(ar.LookupBody(**kw), _req(), db=db, current_user=user))


def _create(db, user, camera_id=7, note=None):
    return _run(ar.create_access_request(ar.CreateRequestBody(camera_id=camera_id, note=note),
                                         _req(), db=db, current_user=user))


# ── 查詢 ──────────────────────────────────────────────────────────────────────
def test_lookup_not_exists(db):
    assert _lookup(db, _user(db, 1), ip_address="10.0.0.9", port=8181) == {"exists": False}


def test_lookup_has_access_returns_name(db):
    u = _user(db, 1); guest_camera(db, 7, u, "photos_stream")
    r = _lookup(db, u, ip_address="192.168.108.1", port=8181)
    assert r == {"exists": True, "camera_id": 7, "has_access": True, "camera_name": "北屯工地 A 棟"}


def _lock(db, user, camera_id):
    """讓相機進入暫停鎖定（與 test_billing_v2_lock_gate 的 world 同一套最小資料）。"""
    plan = BillingPlanV2(name="月", term="monthly", cycle="monthly", price=1)
    db.add(plan); db.commit()
    db.add(BillingSubscriptionV2(
        camera_id=camera_id, camera_name="cam", camera_serial="2025061200099", customer_id=user.id,
        plan_id=plan.id, plan_name="月", term="monthly", cycle="monthly", price=1,
        start_date=date(2026, 8, 1), anchor_day=1, term_start=date(2026, 8, 1), status="suspended"))
    db.commit()
    invalidate_lock_cache()


def test_lookup_non_admin_with_other_serial_gets_only_four_keys(db):
    """非平台管理員即使有權限、序號不同，也只拿到四個欄位（換機判斷不外流）。"""
    u = _user(db, 1); guest_camera(db, 7, u, "photos_stream")
    r = _lookup(db, u, ip_address="192.168.108.1", port=8181, serial="2025061200111")
    assert r == {"exists": True, "camera_id": 7, "has_access": True, "camera_name": "北屯工地 A 棟"}


def test_lookup_non_admin_on_locked_camera_gets_no_serial_or_ip(db):
    """計費鎖定中的相機，非管理員不得經由查詢拿到序號或 IP（GET /cameras 同樣剝除）。"""
    u = _user(db, 1); guest_camera(db, 7, u, "photos_stream")
    _lock(db, _user(db, 2, "reseller"), 7)
    r = _lookup(db, u, ip_address="192.168.108.1", port=8181, serial="2025061200111")
    assert r == {"exists": True, "camera_id": 7, "has_access": True, "camera_name": "北屯工地 A 棟"}
    assert "current_serial" not in r and "ip_address" not in r


def test_lookup_admin_ip_match_without_serial_full_response(db):
    r = _lookup(db, _user(db, 1, "symotus_admin"), ip_address="192.168.108.1", port=8181)
    assert r == {"exists": True, "camera_id": 7, "has_access": True, "camera_name": "北屯工地 A 棟",
                 "matched_by": "ip", "replacement_candidate": False,
                 "current_serial": "2025061200099", "ip_address": "192.168.108.1"}


# ── 換機判斷（2026-12-30）：新機接上原路由器時 IP 相同、序號不同 ────────────────
def test_lookup_ip_match_with_other_serial_is_replacement(db):
    r = _lookup(db, _user(db, 1, "symotus_admin"), ip_address="192.168.108.1", port=8181, serial="2025061200111")
    assert r["camera_id"] == 7
    assert r["matched_by"] == "ip" and r["replacement_candidate"] is True
    assert r["current_serial"] == "2025061200099"


def test_lookup_serial_match_is_not_replacement(db):
    r = _lookup(db, _user(db, 1, "symotus_admin"), ip_address="192.168.109.1", port=8181, serial="2025061200099")
    assert r["matched_by"] == "serial" and r["replacement_candidate"] is False


def test_lookup_camera_without_serial_is_same_camera(db):
    """相機還沒讀到序號（pending）：當作同一台，不要叫人換機。"""
    r = _lookup(db, _user(db, 1, "symotus_admin"), ip_address="192.168.109.1", port=8181, serial="2025061200111")
    assert r["camera_id"] == 8 and r["replacement_candidate"] is False


def test_lookup_released_camera_is_replacement(db, monkeypatch):
    """已撤下裝置的相機沒有目前序號，感應到新機就是要接上去。"""
    async def _cams():
        return [{**CAMERAS[1], "binding_status": "released"}]
    monkeypatch.setattr(ar, "_all_cameras", _cams)
    r = _lookup(db, _user(db, 1, "symotus_admin"), ip_address="192.168.109.1", port=8181, serial="2025061200111")
    assert r["replacement_candidate"] is True and r["current_serial"] is None


def test_lookup_no_access_does_not_leak_replacement_info(db):
    r = _lookup(db, _user(db, 1), ip_address="192.168.108.1", port=8181, serial="2025061200111")
    assert r == {"exists": True, "camera_id": 7, "has_access": False, "request_pending": False}


def test_lookup_no_access_hides_name(db):
    r = _lookup(db, _user(db, 1), ip_address="192.168.108.1", port=8181)
    assert r == {"exists": True, "camera_id": 7, "has_access": False, "request_pending": False}
    assert "camera_name" not in r


def test_lookup_serial_wins_over_ip(db):
    """序號比得到就用序號，即使 IP 指向另一台。"""
    r = _lookup(db, _user(db, 1, "symotus_admin"), ip_address="192.168.109.1", port=8181, serial="2025061200099")
    assert r["camera_id"] == 7 and r["has_access"] is True


def test_lookup_port_must_match(db):
    assert _lookup(db, _user(db, 1), ip_address="192.168.108.1", port=80) == {"exists": False}


def test_lookup_requires_ip_or_serial(db):
    with pytest.raises(HTTPException) as e:
        _lookup(db, _user(db, 1))
    assert e.value.status_code == 400


# ── 送出 ──────────────────────────────────────────────────────────────────────
def test_create_and_dedupe(db):
    u = _user(db, 1)
    a = _create(db, u, note="  我是現場工程師 ")
    assert a["status"] == "pending"
    row = db.query(CameraAccessRequest).one()
    assert row.camera_name == "北屯工地 A 棟" and row.note == "我是現場工程師"
    again = _create(db, u)
    assert again == {"id": a["id"], "status": "pending", "reused": True}
    assert db.query(CameraAccessRequest).count() == 1
    assert _lookup(db, u, ip_address="192.168.108.1", port=8181)["request_pending"] is True
    assert db.query(AuditLog).filter(AuditLog.action == "camera_access_request").count() == 1


def test_create_rejects_when_already_has_access(db):
    u = _user(db, 1); guest_camera(db, 7, u, "stream_only")
    with pytest.raises(HTTPException) as e:
        _create(db, u)
    assert e.value.status_code == 400 and e.value.detail["code"] == "ALREADY_HAS_ACCESS"


def test_create_unknown_camera_404(db):
    with pytest.raises(HTTPException) as e:
        _create(db, _user(db, 1), camera_id=999)
    assert e.value.status_code == 404


# ── 可核准的人與可見範圍 ──────────────────────────────────────────────────────
def test_approvers_are_owner_reseller_and_platform(db):
    """只有平台與負責的二房東能決定；客戶就算拿到「全功能管理」也不能替別人開權限。"""
    owner = _user(db, 2, "reseller"); own_camera(db, 7, owner)
    eu = _user(db, 3); customer_camera(db, 7, eu, "full", reseller=owner)
    _user(db, 4, "reseller"); _user(db, 9, "symotus_admin")
    assert ar.approver_ids(db, 7) == [2, 9]


def test_restricted_job_role_cannot_decide(db):
    """同一家二房東的「技術安裝」沒有授權權限：不會收到通知，也不能核准。"""
    from models import Organization
    from permissions.writes import set_member
    owner = _user(db, 2, "reseller"); own_camera(db, 7, owner)
    inst = add_user(db, 5, "reseller"); set_member(db, inst, db.get(Organization, owner.org_id), "reseller.installer")
    db.commit()
    rid = _create(db, _user(db, 1))["id"]
    assert ar.approver_ids(db, 7) == [2] and ar.list_incoming(db=db, current_user=inst) == []
    with pytest.raises(HTTPException) as e:
        ar.approve_access_request(rid, ar.ApproveBody(), db=db, current_user=inst)
    assert e.value.status_code == 404


def test_incoming_scope(db):
    requester = _user(db, 1); owner = _user(db, 2, "reseller"); other = _user(db, 3, "reseller")
    admin = _user(db, 9, "symotus_admin")
    own_camera(db, 7, owner); own_camera(db, 8, other); guest_camera(db, 7, other)
    _create(db, requester, 7)

    mine = ar.list_incoming(db=db, current_user=owner)
    assert [r["camera_id"] for r in mine] == [7]
    assert mine[0]["requester_name"] == "u1" and mine[0]["requester_email"] == "u1@x.com"
    assert ar.list_incoming(db=db, current_user=other) == []       # 只是這台的訪客，看不到
    assert ar.list_incoming(db=db, current_user=requester) == []
    assert len(ar.list_incoming(db=db, current_user=admin)) == 1


# ── 核准／拒絕 ────────────────────────────────────────────────────────────────
def test_approve_grants_chosen_level(db):
    requester = _user(db, 1); owner = _user(db, 2, "reseller"); own_camera(db, 7, owner)
    rid = _create(db, requester)["id"]
    out = ar.approve_access_request(rid, ar.ApproveBody(permission_level="stream_only"),
                                         db=db, current_user=owner)
    assert out["status"] == "approved"
    g = active_grant(db, 7, requester.org_id)              # 核准後替他建立客戶組織並授權
    assert (g.level, g.granted_by_org_id, g.source) == ("stream_only", owner.org_id, "manual")
    assert db.get(User, 1).reseller_id == 2          # 從屬樹回填
    assert ar.list_incoming(db=db, current_user=owner) == []
    done = ar.list_incoming(status="all", db=db, current_user=owner)[0]
    assert done["status"] == "approved" and done["decided_by_name"] == "u2"


def test_approve_twice_409_and_bad_level_400(db):
    requester = _user(db, 1); admin = _user(db, 9, "symotus_admin")
    rid = _create(db, requester)["id"]
    with pytest.raises(HTTPException) as e:
        ar.approve_access_request(rid, ar.ApproveBody(permission_level="root"), db=db, current_user=admin)
    assert e.value.status_code == 400
    ar.approve_access_request(rid, ar.ApproveBody(), db=db, current_user=admin)
    with pytest.raises(HTTPException) as e:
        ar.approve_access_request(rid, ar.ApproveBody(), db=db, current_user=admin)
    assert e.value.status_code == 409 and e.value.detail["code"] == "REQUEST_ALREADY_DECIDED"


def test_non_approver_gets_404(db):
    """沒有全功能管理權限的人不該知道請求存在；請求者自己也不能核准自己。"""
    requester = _user(db, 1); viewer = _user(db, 3); guest_camera(db, 7, viewer)
    rid = _create(db, requester)["id"]
    for who in (viewer, requester):
        with pytest.raises(HTTPException) as e:
            ar.approve_access_request(rid, ar.ApproveBody(), db=db, current_user=who)
        assert e.value.status_code == 404
        with pytest.raises(HTTPException) as e:
            ar.reject_access_request(rid, db=db, current_user=who)
        assert e.value.status_code == 404
    assert db.query(CameraGrant).count() == 0


def test_reject_grants_nothing_and_allows_new_request(db):
    requester = _user(db, 1); admin = _user(db, 9, "symotus_admin")
    rid = _create(db, requester)["id"]
    assert ar.reject_access_request(rid, db=db, current_user=admin)["status"] == "rejected"
    assert db.query(CameraGrant).count() == 0 and db.query(GuestGrant).count() == 0
    assert _create(db, requester)["id"] != rid          # 被拒絕後可以再送一次


# ── LINE 通知 ─────────────────────────────────────────────────────────────────
def test_notify_payloads_only_active_line(db):
    _user(db, 1); _user(db, 2)
    db.add_all([
        UserLineAccount(user_id=2, line_user_id="Uactive", is_active=True),
        UserLineAccount(user_id=2, line_user_id="Uold", is_active=False),
    ]); db.commit()
    ps = notifier.new_request_payloads(db, [1, 2], "小明", "北屯工地 A 棟")
    assert [p["to"] for p in ps] == ["Uactive"]
    flex = ps[0]["messages"][0]
    assert "小明" in flex["contents"]["body"]["contents"][1]["text"]
    assert flex["contents"]["footer"]["contents"][0]["action"]["uri"].endswith("/shares?tab=requests")

    ok = notifier.decision_payloads(db, 2, "北屯工地 A 棟", True, 7)
    assert ok[0]["messages"][0]["contents"]["footer"]["contents"][0]["action"]["uri"].endswith("/camera/7")
    assert notifier.decision_payloads(db, 1, "x", False, 7) == []     # 沒綁 LINE 就不推
