"""同一個請求同時（或亂序）送達時，只能生效一次。

SQLite 沒有列鎖，這些題目要用真的 PostgreSQL：設 TEST_PG_URL 才會跑，CI 會設。
"""
import asyncio
import os
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from auth import create_access_token, create_gdrive_callback_ticket
from database import get_db
from models import (Base, CameraAccessRequest, CameraGrant, CameraInvitation, GDriveJob, Organization, RefreshToken,
                    ResellerCustomer, TimelapsJob, User, UserLineAccount)
from permissions.writes import ensure_org, set_ownership

PG = os.environ.get("TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG, reason="未設定 TEST_PG_URL")
N = 8
CAM = 7


@pytest.fixture(scope="module")
def Session():
    name = f"race_test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(PG, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE DATABASE {name}"))
    engine = create_engine(make_url(PG).set(database=name), pool_size=N * 2, max_overflow=N * 2)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, autocommit=False, autoflush=False)
    engine.dispose()
    with admin.connect() as c:
        c.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    admin.dispose()


@pytest.fixture()
def pushes(monkeypatch):
    """攔下所有 LINE 推播，回傳收件紀錄。"""
    from services import access_request_notifier, job_notifier
    sent = []

    async def job_push(line_id, *a):
        sent.append(line_id)

    async def request_push(payload):
        sent.append(payload["to"])

    job_notifier._recent.clear()
    monkeypatch.setattr(job_notifier, "send_job_push", job_push)
    monkeypatch.setattr(access_request_notifier, "_send", request_push)
    yield sent
    job_notifier._recent.clear()


@pytest.fixture()
def client(Session, monkeypatch, pushes):
    from routers import access_requests, auth, gdrive, invitations, jobs

    async def no_camera_token(*a, **k):
        return {}

    async def cameras():
        return [{"id": CAM, "name": "cam"}]

    for mod in (auth, invitations):
        monkeypatch.setattr(mod, "get_camera_token", no_camera_token)
        monkeypatch.setattr(mod, "_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(access_requests, "_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(access_requests, "_all_cameras", cameras)

    def db():
        with Session() as s:
            yield s

    app = FastAPI()
    for mod in (auth, invitations, access_requests, gdrive, jobs):
        app.include_router(mod.router)
    app.dependency_overrides[get_db] = db
    with TestClient(app) as c:
        yield c


class World:
    """每題一組全新的二房東（負責相機 CAM）與訪客。"""

    def __init__(self, Session):
        with Session() as db:
            tag = uuid.uuid4().hex[:8]
            self.reseller = self._user(db, f"r{tag}", "reseller")
            self.guest = self._user(db, f"g{tag}", "end_user")
            set_ownership(db, CAM, db.get(User, self.reseller).org_id, source="manual")
            db.commit()
            self.tag = tag
            self.R, self.G = (
                {"Authorization": "Bearer " + create_access_token(db.get(User, u), db)}
                for u in (self.reseller, self.guest))

    @staticmethod
    def _user(db, name, role):
        u = User(username=name, email=f"{name}@t.com", hashed_password="x", role=role, is_active=True)
        db.add(u)
        db.flush()
        ensure_org(db, u)
        db.add(UserLineAccount(user_id=u.id, line_user_id=f"L{name}", is_active=True))
        db.flush()
        return u.id


@pytest.fixture()
def w(Session):
    return World(Session)


def _add(Session, obj):
    with Session() as db:
        db.add(obj)
        db.commit()
        return obj.id


def _together(fn):
    """N 個執行緒等齊了才一起送，回傳各狀態碼的次數與回應。"""
    gate = threading.Barrier(N)

    def go(i):
        gate.wait()
        return fn(i)

    with ThreadPoolExecutor(N) as pool:
        out = list(pool.map(go, range(N)))
    return Counter(r.status_code for r in out), out


def _drain(client):
    client.portal.call(asyncio.sleep, 0.1)   # 讓排進 event loop 的推播跑完


def test_refresh_token同時換發_只有一組成功(client, Session, w):
    for n in range(10):   # 檢查到寫入的間隔很短，單輪不一定撞得到
        tok = f"rt{w.tag}{n}"
        _add(Session, RefreshToken(user_id=w.guest, token=tok, expires_at=datetime.utcnow() + timedelta(days=1)))
        codes, _ = _together(lambda i: client.post("/auth/refresh", json={"refresh_token": tok}))
        assert codes == {200: 1, 401: N - 1}
    with Session() as db:
        assert db.query(RefreshToken).filter_by(user_id=w.guest, revoked=False).count() == 10


def test_名額1的分享連結_同時註冊只建一個帳號(client, Session, w):
    _add(Session, CameraInvitation(token=w.tag, camera_id=CAM, inviter_id=w.reseller, signup_limit=1,
                                   permission_level="photos_stream", status="pending"))
    codes, _ = _together(lambda i: client.post(f"/invitations/signup/{w.tag}", json={
        "username": f"s{w.tag}{i}", "email": f"s{w.tag}{i}@t.com", "password": "password1"}))
    assert codes == {200: 1, 400: N - 1}
    with Session() as db:
        assert db.query(User).filter(User.username.like(f"s{w.tag}%")).count() == 1
        assert db.query(CameraInvitation).filter_by(token=w.tag).one().signup_count == 1


def test_同時申請存取_只有一筆且只通知一次(client, Session, w, pushes):
    codes, _ = _together(lambda i: client.post("/access-requests", json={"camera_id": CAM}, headers=w.G))
    _drain(client)
    assert codes == {200: N}
    with Session() as db:
        assert db.query(CameraAccessRequest).filter_by(requester_id=w.guest).count() == 1
    assert pushes == [f"Lr{w.tag}"]


def _request(Session, w):
    return _add(Session, CameraAccessRequest(camera_id=CAM, camera_name="cam", requester_id=w.guest, status="pending"))


def test_同時核准_只生效一次(client, Session, w, pushes):
    rid = _request(Session, w)
    with Session() as db:
        orgs = db.query(Organization).count()
    codes, _ = _together(lambda i: client.post(f"/access-requests/{rid}/approve", json={}, headers=w.R))
    _drain(client)
    assert codes == {200: 1, 409: N - 1}
    assert pushes == [f"Lg{w.tag}"]
    with Session() as db:
        assert db.query(Organization).count() == orgs + 1
        org_id = db.get(User, w.guest).org_id
        assert db.query(CameraGrant).filter_by(org_id=org_id, camera_id=CAM).count() == 1


def test_同時拒絕_只通知一次(client, Session, w, pushes):
    rid = _request(Session, w)
    codes, _ = _together(lambda i: client.post(f"/access-requests/{rid}/reject", headers=w.R))
    _drain(client)
    assert codes == {200: 1, 409: N - 1}
    assert pushes == [f"Lg{w.tag}"]


def test_同一帳號同時建組織_只建一個(Session, w):
    """核准、接受分享連結、改所屬二房東都經過 ensure_org。"""
    gate = threading.Barrier(N)

    def go(_):
        with Session() as db:
            u = db.get(User, w.guest)
            u.reseller_id = w.reseller
            gate.wait()
            ensure_org(db, u)
            db.commit()
            return u.org_id

    with ThreadPoolExecutor(N) as pool:
        ids = set(pool.map(go, range(N)))
    assert len(ids) == 1
    with Session() as db:
        assert db.query(Organization).filter_by(name=f"g{w.tag}").count() == 1
        assert db.query(ResellerCustomer).filter_by(end_user_org_id=ids.pop()).count() == 1


def test_任務完成通知_多執行緒同時觸發只推一次(client, Session, w, pushes):
    from services.job_notifier import schedule_job_notification
    gate = threading.Barrier(N)

    def once(_):
        def work():
            with Session() as db:
                gate.wait()
                return schedule_job_notification(db, "camera", w.tag, w.reseller, "x", "completed")

        async def on_worker():
            from fastapi.concurrency import run_in_threadpool
            return await run_in_threadpool(work)

        return client.portal.call(on_worker)

    with ThreadPoolExecutor(N) as pool:
        assert sum(pool.map(once, range(N))) == 1
    _drain(client)
    assert pushes == [f"Lr{w.tag}"]


def test_同時續傳Drive任務_只啟動一條下載(client, Session, w, monkeypatch):
    from services import gdrive_pipeline, google_oauth
    started = []

    async def token(_):
        return {"access_token": "g", "expires_in": 3600}

    monkeypatch.setattr(google_oauth, "_refresh_access_token", token)
    monkeypatch.setattr(gdrive_pipeline, "_launch_gdrive_pipeline", lambda job_id, **k: started.append(job_id))
    jid = _add(Session, GDriveJob(user_id=w.reseller, status="interrupted", google_refresh_token="rt",
                                  job_params='{"folder_ids": ["f"]}'))
    codes, _ = _together(lambda i: client.post(f"/jobs/gdrive/{jid}/resume", headers=w.R))
    assert started == [jid]
    assert set(codes) <= {200, 409}


def test_同時收到完成與處理中回報_最後一定是完成(client, Session, w, monkeypatch):
    from routers import jobs
    monkeypatch.setattr(jobs, "CAMERA_SERVICE_KEY", "svc")
    mixed = ["completed" if i % 2 else "processing" for i in range(N)]
    for n in range(5):
        jid = _add(Session, GDriveJob(user_id=w.reseller, status="processing", spark_job_id="s"))
        url = f"/jobs/gdrive/callback/{jid}?t={create_gdrive_callback_ticket(jid)}"
        _together(lambda i: client.post(url, json={"status": mixed[i]}))
        key = f"{w.tag}{n}"
        _add(Session, TimelapsJob(user_id=w.reseller, job_id=key, camera_id=CAM, status="processing"))
        _together(lambda i: client.put(f"/jobs/internal/{key}", headers={"x-service-key": "svc"},
                                       json={"status": mixed[i]}))
        with Session() as db:
            assert db.get(GDriveJob, jid).status == "completed"
            assert db.query(TimelapsJob).filter_by(job_id=key).one().status == "completed"
