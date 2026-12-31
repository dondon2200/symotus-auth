"""暫停訂閱時停拍、停上傳（services/service_hold.py）：什麼時候要求、什麼時候放開、送不到怎麼補。"""
import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI, HTTPException

import routers.billing as billing_mod
from models import BillingBill, BillingSubscriptionV2, CameraServiceHold
from routers import cameras as cameras_mod
from routers.billing import router as billing_router
from services import service_hold as sh
from services.billing_dates import taipei_today
from tests.perm_helpers import own_camera

TODAY = taipei_today()
CAM = 44
REAL_PUT = sh._put      # conftest 會把 _put 換成假的；這裡留一份真的來測組出的請求


@pytest.fixture()
def app():
    a = FastAPI()
    a.include_router(billing_router)
    return a


@pytest.fixture(autouse=True)
def _no_camera_backend(monkeypatch):
    async def fake_resolve(cid):
        return f"cam{cid}", f"SER{cid}"
    monkeypatch.setattr(billing_mod, "_resolve_camera", fake_resolve)


@pytest.fixture()
def h(auth_headers, make_user):
    return auth_headers(make_user("adm", "adm@test.com", role="symotus_admin"))


@pytest.fixture()
def alice(make_user):
    return make_user("alice", "alice@test.com", role="reseller")


@pytest.fixture()
def make_sub(client, h, alice):
    pid = client.post("/billing/admin/plans", headers=h,
                      json={"name": "月", "term": "monthly", "cycle": "monthly", "price": 1500}).json()["id"]

    def _make(start=TODAY, cam=CAM):
        r = client.post("/billing/admin/subscriptions", headers=h, json={
            "camera_ids": [cam], "customer_id": alice.id, "plan_id": pid, "start_date": start.isoformat()})
        return r.json()["results"][0]["subscription_id"]
    return _make


@pytest.fixture()
def post(client, h):
    def _post(sid, action, body=None, status=200):
        r = client.post(f"/billing/admin/subscriptions/{sid}/{action}", headers=h, json=body)
        assert r.status_code == status, r.text
        return r.json()
    return _post


def _row(db, cam=CAM):
    db.expire_all()
    return db.get(CameraServiceHold, cam)


def _make_due(db, cam=CAM):
    _row(db, cam).next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()


# ── 什麼時候停、什麼時候放 ──

def test_暫停就停拍_恢復就放開(make_sub, post, hold_calls):
    sid = make_sub()
    out = post(sid, "suspend")
    assert hold_calls == [(CAM, True)]
    assert out["service_hold"]["hold"] is True and out["service_hold"]["delivered"] is True
    out = post(sid, "resume")
    assert hold_calls == [(CAM, True), (CAM, False)]
    assert out["status"] == "active"
    assert out["service_hold"]["hold"] is False and out["service_hold"]["delivered"] is True


def test_逾期未處置不停拍(client, h, make_sub, hold_calls):
    make_sub(TODAY - timedelta(days=40))
    assert client.get("/billing/admin/overdue", headers=h).json()["undecided"] == 1
    assert hold_calls == []


def test_直接結束訂閱不停拍_也沒東西可重送(make_sub, post, hold_calls):
    sid = make_sub()
    assert post(sid, "end", {"reason": "terminated"})["service_hold"] is None
    post(sid, "release-lock")
    post(sid, "service-hold", {}, status=409)
    assert hold_calls == []


def test_暫停後結束維持停拍_解除鎖定才放開(make_sub, post, hold_calls):
    sid = make_sub()
    post(sid, "suspend")
    assert post(sid, "end", {"reason": "non_payment"})["service_hold"]["hold"] is True
    assert hold_calls == [(CAM, True)]
    post(sid, "release-lock")
    assert hold_calls == [(CAM, True), (CAM, False)]


def test_結束後建立新訂閱會放開舊的停拍(client, h, make_sub, post, hold_calls):
    old = make_sub()
    post(old, "suspend")
    post(old, "end", {"reason": "non_payment"})
    new = make_sub(TODAY + timedelta(days=7))      # 預定中也立即解鎖（spec S12b）
    assert hold_calls == [(CAM, True), (CAM, False)]
    subs = {s["id"]: s for s in client.get("/billing/admin/subscriptions", headers=h).json()}
    assert subs[old]["service_hold"] is None and subs[new]["service_hold"]["hold"] is False


def test_解除舊訂閱的鎖定_不影響新訂閱的停拍(make_sub, post, hold_calls):
    old = make_sub()
    post(old, "end", {"reason": "terminated"})
    post(make_sub(), "suspend")
    post(old, "release-lock")
    assert hold_calls == [(CAM, True)]


def test_逾期處置批次暫停_收款後恢復(client, h, make_sub, db, hold_calls):
    sids = [make_sub(TODAY - timedelta(days=40), cam) for cam in (44, 45)]
    client.post("/billing/admin/overdue/apply", headers=h, json={
        "actions": [{"subscription_id": s, "action": "suspend"} for s in sids]})
    assert sorted(hold_calls) == [(44, True), (45, True)]
    ids = [b.id for b in db.query(BillingBill).filter(BillingBill.subscription_id == sids[0],
                                                      BillingBill.due_date < TODAY)]
    client.post("/billing/admin/bills/mark-paid", headers=h, json={
        "bill_ids": ids, "paid_on": TODAY.isoformat(), "resume_subscriptions": True})
    assert hold_calls[2:] == [(44, False)]


def test_關掉開關就只鎖入口_仍可另外停拍(make_sub, post, hold_calls, monkeypatch):
    monkeypatch.setattr(sh, "HOLD_ON_SUSPEND", False)
    sid = make_sub()
    out = post(sid, "suspend")
    assert out["locked"] == "suspended" and out["service_hold"] is None and hold_calls == []
    assert post(sid, "service-hold", {})["service_hold"]["hold"] is True
    assert hold_calls == [(CAM, True)]


# ── 送不到 ──

def test_連不上時訂閱照樣暫停_之後自動補送(make_sub, post, db, hold_calls):
    sid = make_sub()
    hold_calls.error = sh.ERR_UNREACHABLE
    out = post(sid, "suspend")
    assert out["status"] == "suspended"
    assert out["service_hold"]["delivered"] is False and out["service_hold"]["error"] == "UNREACHABLE"
    asyncio.run(sh.deliver_due())            # 還沒到補送時間
    assert len(hold_calls) == 1
    hold_calls.error = None
    _make_due(db)
    asyncio.run(sh.deliver_due())
    assert hold_calls == [(CAM, True), (CAM, True)]
    r = _row(db)
    assert r.delivered_at and r.last_error is None
    asyncio.run(sh.deliver_due())            # 已送達就不再送
    assert len(hold_calls) == 2


def test_停拍還沒送到就恢復_仍要送恢復(make_sub, post, hold_calls):
    """逾時的那次可能其實有生效，所以不能當成沒停過。"""
    sid = make_sub()
    hold_calls.error = sh.ERR_UNREACHABLE
    post(sid, "suspend")
    hold_calls.error = None
    assert post(sid, "resume")["service_hold"]["delivered"] is True
    assert hold_calls == [(CAM, True), (CAM, False)]


def test_補送間隔最長十分鐘(make_sub, post, db, hold_calls):
    sid = make_sub()
    hold_calls.error = sh.ERR_BACKEND
    post(sid, "suspend")
    for _ in range(8):
        _make_due(db)
        asyncio.run(sh.deliver_due())
    wait = _row(db).next_attempt_at - datetime.utcnow()
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10)


def test_連不上就停止這一輪_單台被拒則繼續下一台(make_sub, post, db, hold_calls):
    hold_calls.error = sh.ERR_BACKEND
    for cam in (44, 45):
        post(make_sub(cam=cam), "suspend")
    del hold_calls[:]
    for error, expected in ((sh.ERR_BACKEND, 2), (sh.ERR_UNREACHABLE, 1)):
        hold_calls.error = error
        _make_due(db, 44)
        _make_due(db, 45)
        del hold_calls[:]
        asyncio.run(sh.deliver_due())
        assert len(hold_calls) == expected


def test_缺FTP位址不自動重送_補填後送出且不保存(make_sub, post, db, hold_calls):
    sid = make_sub()
    post(sid, "suspend")
    hold_calls.error = sh.ERR_NEEDS_FTP
    out = post(sid, "resume")
    assert out["status"] == "active" and out["service_hold"]["error"] == "NEEDS_FTP_SERVER"
    assert _row(db).next_attempt_at is None
    post(sid, "service-hold", {"restore_ftp_server": "ftp://bad host/"}, status=422)
    hold_calls.error = None
    assert post(sid, "service-hold", {"restore_ftp_server": "ftp.example.com"})["service_hold"]["delivered"] is True
    assert hold_calls[-1] == (CAM, False, "ftp.example.com")


def test_送的途中要求改變_舊結果不算數(make_sub, post, db, monkeypatch):
    sid = make_sub()

    async def slow_put(camera_id, subscription_id, hold, ftp):
        if hold:    # 停拍送到一半，admin 按了恢復
            sub = db.get(BillingSubscriptionV2, sid)
            sh.request_release(db, sub)
            db.commit()
        return None

    monkeypatch.setattr(sh, "_put", slow_put)
    post(sid, "suspend")
    r = _row(db)
    assert r.hold is False and r.delivered_at is None
    asyncio.run(sh.deliver_due())
    assert _row(db).delivered_at is not None


def test_訂閱已不鎖定卻仍停拍_背景會補恢復(make_sub, post, db, hold_calls):
    sid = make_sub()
    post(sid, "suspend")
    sh._release_orphans()                     # 暫停中：不動
    assert _row(db).hold is True
    db.get(BillingSubscriptionV2, sid).status = "active"      # 例如退回舊版期間按了恢復
    db.commit()
    sh._release_orphans()
    asyncio.run(sh.deliver_due())
    assert hold_calls == [(CAM, True), (CAM, False)]


# ── 送給 Camera Backend 的內容 ──

@pytest.mark.parametrize("status,hold,expected", [
    (200, True, None), (409, False, sh.ERR_NEEDS_FTP), (409, True, sh.ERR_BACKEND),
    (404, True, sh.ERR_NOT_FOUND), (500, True, sh.ERR_BACKEND), (None, True, sh.ERR_UNREACHABLE)])
def test_請求內容與錯誤對應(monkeypatch, status, hold, expected):
    seen = {}

    def handler(req):
        if status is None:
            raise httpx.ConnectError("down")
        seen.update(method=req.method, path=req.url.path, body=req.read().decode())
        return httpx.Response(status, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(sh.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(handler), **k))

    async def headers():
        return {"Authorization": "Bearer t"}
    monkeypatch.setattr(sh, "_platform_headers", headers)
    assert asyncio.run(REAL_PUT(CAM, 9, hold, None)) == expected
    if status:
        import json
        body = json.loads(seen["body"])
        assert (seen["method"], seen["path"]) == ("PUT", f"/api/cameras/{CAM}/service-hold")
        assert body["stop_capture"] is hold and body["stop_upload"] is hold and body["reason"] == "paused"
        assert "restore_ftp_server" not in body


def test_換不到token算連不上(monkeypatch):
    async def headers():
        raise HTTPException(502, "x")
    monkeypatch.setattr(sh, "_platform_headers", headers)
    assert asyncio.run(REAL_PUT(CAM, 9, True, None)) == sh.ERR_UNREACHABLE


# ── 權限 ──

def test_非管理員不能碰(client, make_sub, post, auth_headers, alice, db, hold_calls):
    sid = make_sub()
    ha = auth_headers(alice)
    assert client.get(f"/billing/admin/subscriptions/{sid}/service-hold", headers=ha).status_code == 403
    assert client.post(f"/billing/admin/subscriptions/{sid}/service-hold", headers=ha, json={}).status_code == 403
    post(sid, "suspend")
    assert "service_hold" not in client.get("/billing/my/subscriptions", headers=ha).json()[0]


@pytest.mark.parametrize("path", ["service-hold", "Service-Hold", "service%2Dhold", "./service-hold"])
@pytest.mark.parametrize("method", ["PUT", "GET"])
def test_通用代理不讓非管理員碰停拍(db, alice, path, method):
    own_camera(db, CAM, alice)

    class Req:
        query_params = {}
    Req.method = method
    with pytest.raises(HTTPException) as ei:
        asyncio.run(cameras_mod.proxy_camera_api(CAM, Req(), path, current_user=alice, db=db))
    assert ei.value.status_code == 403


def test_刪除相機一併清掉停拍紀錄(make_sub, post, db):
    from permissions.writes import purge_camera
    post(make_sub(), "suspend")
    purge_camera(db, CAM)
    db.commit()
    assert _row(db) is None
