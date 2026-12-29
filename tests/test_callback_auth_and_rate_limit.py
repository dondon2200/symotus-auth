"""回呼端點驗證與登入限流（2026-12-27 盤點第一批）。"""
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services import spark_jobs
import routers.jobs as jobs_module
from routers import gdrive as gdrive_routes
from auth import create_access_token, create_gdrive_callback_ticket, create_video_ticket
from database import engine, get_db
from models import GDriveJob, TimelapsJob
from services import rate_limit as rl


@pytest.fixture()
def env(db, make_user, monkeypatch):
    GDriveJob.__table__.create(bind=engine, checkfirst=True)
    monkeypatch.setattr(spark_jobs, "SPARK_API_KEY", "spark-key")
    monkeypatch.setattr(spark_jobs, "_notify_gdrive_job", lambda *a, **k: None)
    u = make_user("cb", "cb@test.com")
    job = GDriveJob(user_id=u.id, folder_id="f", status="processing")
    db.add(job); db.commit(); db.refresh(job)
    app = FastAPI()
    app.include_router(jobs_module.router)
    app.include_router(gdrive_routes.router)
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app), db, job, u
    db.query(GDriveJob).delete(); db.commit()


def _status(db, job):
    db.refresh(job)
    return job.status


def test_沒帶憑證的回呼被拒且狀態不變(env):
    client, db, job, _ = env
    r = client.post(f"/jobs/gdrive/callback/{job.id}", json={"status": "failed", "error": "偽造"})
    assert r.status_code == 403
    assert _status(db, job) == "processing"


def test_帶送件時的ticket可回呼(env):
    client, db, job, _ = env
    t = create_gdrive_callback_ticket(job.id)
    assert client.post(f"/jobs/gdrive/callback/{job.id}?t={t}", json={"status": "completed"}).status_code == 200
    assert _status(db, job) == "completed"


def test_別的任務或別種用途的ticket不能用(env):
    client, db, job, u = env
    for t in (create_gdrive_callback_ticket(job.id + 1), create_video_ticket(u.id, job.id),
              create_access_token(u, db), "garbage"):
        assert client.post(f"/jobs/gdrive/callback/{job.id}?t={t}", json={"status": "failed"}).status_code == 403
    assert _status(db, job) == "processing"


def test_回呼可用正確的api_key_錯的不行(env):
    client, db, job, _ = env
    url = f"/jobs/gdrive/callback/{job.id}"
    assert client.post(url, json={"status": "failed"}, headers={"x-api-key": "nope"}).status_code == 403
    assert client.post(url, json={"status": "completed"}, headers={"x-api-key": "spark-key"}).status_code == 200


def test_沒帶content_type的回呼照收(env):
    """正式 app 關掉 strict_content_type：Spark 的標頭不在我們控制內。"""
    from main import app
    assert app.router.strict_content_type is False


@pytest.mark.parametrize("configured", ["", "svc"])
def test_internal端點不接受舊的固定字串(env, monkeypatch, configured):
    client, *_ = env
    monkeypatch.setattr(jobs_module, "CAMERA_SERVICE_KEY", configured)
    for headers in ({}, {"x-service-key": ""}, {"x-service-key": "spark-callback"}):
        assert client.put("/jobs/internal/x", json={}, headers=headers).status_code == 403


# ── 用戶端 IP ───────────────────────────────────────────────────────────

class Req:
    def __init__(self, xff=None, peer="172.18.0.5"):
        self.headers = {"x-forwarded-for": xff} if xff else {}
        self.client = type("C", (), {"host": peer})() if peer else None


@pytest.mark.parametrize("xff,peer,expected", [
    ("8.8.8.8, 172.18.0.1", "172.18.0.5", "8.8.8.8"),            # 正常：外層代理附加真實 IP
    ("1.1.1.1, 8.8.8.8, 172.18.0.1", "172.18.0.5", "8.8.8.8"),   # 用戶端偽造的左段不採信
    ("亂寫, 8.8.8.8", "172.18.0.5", "8.8.8.8"),
    ("9.9.9.9", "8.8.8.8", "8.8.8.8"),                            # 公開來源直連：標頭整個不採信
    ("192.168.1.9, 172.18.0.1", "172.18.0.5", "192.168.1.9"),    # 內網使用者
    (None, "172.18.0.5", "172.18.0.5"),
    ("::ffff:8.8.8.8, 10.0.0.1", "172.18.0.5", "8.8.8.8"),
    (None, None, "unknown"),
])
def test_client_ip(xff, peer, expected):
    assert rl.client_ip(Req(xff, peer)) == expected


def test_換假ip不能繞過限流():
    rl._rl_buckets.clear()
    for i in range(3):
        rl.rate_limit(Req(f"1.2.3.{i}, 8.8.8.8, 172.18.0.1"), "login", 3)
    with pytest.raises(HTTPException) as e:
        rl.rate_limit(Req("1.2.3.99, 8.8.8.8, 172.18.0.1"), "login", 3)
    assert e.value.status_code == 429
    rl.rate_limit(Req("8.8.4.4, 172.18.0.1"), "login", 3)   # 別的來源不受影響
    rl._rl_buckets.clear()


# ── 晚到或亂序的回報（2026-12-28 冪等測試）─────────────────────────────

@pytest.mark.parametrize("current,incoming,ok", [
    ("processing", "completed", True), ("processing", "failed", True), ("pending", "processing", True),
    ("completed", "completed", True), ("completed", "processing", False), ("completed", "failed", False),
    ("Completed", "processing", False), ("failed", "completed", True), ("failed", "processing", False),
    (None, "processing", True),
])
def test_accepts_status(current, incoming, ok):
    assert spark_jobs.accepts_status(current, incoming) is ok


def test_drive回呼亂序_完成後不會倒退也不改完成時間(env):
    client, db, job, _ = env
    url = f"/jobs/gdrive/callback/{job.id}?t={create_gdrive_callback_ticket(job.id)}"
    client.post(url, json={"status": "completed"})
    db.refresh(job)
    done = job.completed_at
    for late in ({"status": "processing"}, {"status": "failed", "error": "晚到"}, {"status": "completed"}):
        assert client.post(url, json=late).status_code == 200
        db.refresh(job)
        assert (job.status, job.completed_at, job.error_message) == ("completed", done, None)


def test_相機任務完成後_晚到的進度不會倒退(env, monkeypatch):
    client, db, _, u = env
    monkeypatch.setattr(jobs_module, "CAMERA_SERVICE_KEY", "svc")
    row = TimelapsJob(user_id=u.id, job_id="late", status="processing")
    db.add(row); db.commit()
    svc = {"x-service-key": "svc"}
    client.put("/jobs/internal/late", json={"status": "completed", "percent_complete": 100}, headers=svc)
    db.refresh(row)
    done = row.completed_at
    client.put("/jobs/internal/late", json={"status": "processing", "percent_complete": 10}, headers=svc)
    me = {"Authorization": f"Bearer {create_access_token(u, db)}"}
    for body in ({"status": "processing", "percent_complete": 10}, {"percent_complete": 10}):
        r = client.put("/jobs/late", json=body, headers=me)
        assert r.status_code == 200 and r.json()["status"] == "completed"
    db.refresh(row)
    assert (row.status, row.percent_complete, row.completed_at) == ("completed", 100, done)
