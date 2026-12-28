"""被分享相機的人看得到那台相機的全部縮時影片（2026-11-30，R-018）。

任務頁改以相機為中心後，客戶（被分享的一方）要拿影片做月報，但影片是擁有者或管理員做的。
讀路徑放寬到「自己有權限的相機」；改、刪仍只限建立者。等級門檻沿用 photos.download：
僅預覽觀看（stream_only）不能下載影片，所以也不列出。
另測建立時存下的 params（失敗後重試要照原樣再送）。
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from database import SessionLocal, engine
from models import GDriveJob, GoogleDriveCredential, TimelapsJob, User
from services import spark_jobs
from routers import gdrive as gdrive_routes, video_share
from routers.jobs import router as jobs_router
from tests.perm_helpers import customer_camera, own_camera


@pytest.fixture()
def jobs_db(db):
    for t in (GoogleDriveCredential.__table__, GDriveJob.__table__, TimelapsJob.__table__):
        t.drop(bind=engine, checkfirst=True)
        t.create(bind=engine, checkfirst=True)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def api(jobs_db, monkeypatch):
    async def _no_sync(db, jobs):
        return None
    monkeypatch.setattr(spark_jobs, "_sync_jobs_with_spark", _no_sync)
    a = FastAPI()
    a.include_router(jobs_router)
    a.include_router(gdrive_routes.router)
    a.include_router(video_share.router)
    with TestClient(a, base_url="https://testserver") as c:
        yield c


@pytest.fixture()
def people(make_user):
    return {
        "owner": make_user("owner", "owner@example.com", password="pw", role="reseller"),
        "client": make_user("client", "client@example.com", password="pw", role="end_user"),
        "stranger": make_user("stranger", "stranger@example.com", password="pw", role="end_user"),
    }


def _seed(db, people, level="photos_stream"):
    owner, client = people["owner"], people["client"]
    db.add_all([
        TimelapsJob(user_id=owner.id, job_id="cam7-owner", camera_id=7, camera_name="工地 A",
                    status="completed", percent_complete=100),
        TimelapsJob(user_id=owner.id, job_id="cam8-owner", camera_id=8, camera_name="工地 B",
                    status="completed", percent_complete=100),
        TimelapsJob(user_id=owner.id, job_id="nocam-owner", camera_id=None, camera_name="舊任務",
                    status="completed", percent_complete=100),
        TimelapsJob(user_id=client.id, job_id="cam9-client", camera_id=9, camera_name="自己的",
                    status="completed", percent_complete=100),
        GDriveJob(user_id=owner.id, status="completed", folder_name="owner folder",
                  fps=30, resolution="1920x1080", total_images=3, downloaded_count=3,
                  spark_job_id="spark-owner", job_params="{}"),
    ])
    db.commit()
    reseller = db.get(User, owner.id)
    own_camera(db, 7, reseller)
    customer_camera(db, 7, db.get(User, client.id), level, reseller=reseller)


def _ids(resp):
    assert resp.status_code == 200, resp.text
    return sorted(j["job_id"] for j in resp.json())


class TestRead:
    def test_被分享者看得到該相機上別人做的影片(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people)
        r = api.get("/jobs", headers=auth_headers(people["client"]))
        # 相機 7 有權限 → 看得到；相機 8 沒權限、沒有相機的舊任務 → 看不到
        assert _ids(r) == ["cam7-owner", "cam9-client"]

    def test_全功能管理者也看得到(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people, level="full")
        assert "cam7-owner" in _ids(api.get("/jobs", headers=auth_headers(people["client"])))

    def test_僅預覽觀看的被分享者看不到(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people, level="stream_only")
        assert _ids(api.get("/jobs", headers=auth_headers(people["client"]))) == ["cam9-client"]

    def test_負責的二房東看得到別人在這台相機做的影片(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people)
        jobs_db.add(TimelapsJob(user_id=people["stranger"].id, job_id="cam7-other", camera_id=7,
                                status="completed", percent_complete=100)); jobs_db.commit()
        assert "cam7-other" in _ids(api.get("/jobs", headers=auth_headers(people["owner"])))

    def test_沒有任何授權的人只看自己的(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people)
        assert _ids(api.get("/jobs", headers=auth_headers(people["stranger"]))) == []

    def test_gdrive任務不因相機授權放寬(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people)
        r = api.get("/jobs/gdrive", headers=auth_headers(people["client"]))
        assert r.status_code == 200 and r.json() == []

    def test_被分享者可簽該相機影片的分享連結_其他相機不行(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people)
        h = auth_headers(people["client"])
        ok = api.post("/jobs/share", headers=h, json={"kind": "camera", "job_id": "cam7-owner"})
        assert ok.status_code == 200, ok.text
        no = api.post("/jobs/share", headers=h, json={"kind": "camera", "job_id": "cam8-owner"})
        assert no.status_code == 404


class TestWriteStaysCreatorOnly:
    def test_被分享者不能刪或改別人的任務(self, api, jobs_db, people, auth_headers):
        _seed(jobs_db, people)
        h = auth_headers(people["client"])
        assert api.delete("/jobs/cam7-owner", headers=h).status_code == 404
        assert api.put("/jobs/cam7-owner", headers=h, json={"percent_complete": 5}).status_code == 404
        assert jobs_db.query(TimelapsJob).filter_by(job_id="cam7-owner").first() is not None


class TestParams:
    def test_建立時的參數存下來並在列表帶回(self, api, jobs_db, people, auth_headers):
        h = auth_headers(people["owner"])
        params = {"fps": 30, "start_date": "2026-11-01", "end_date": "2026-11-30",
                  "target_duration_sec": 60, "rain_fog_detection": True,
                  "darkness_detection": False, "stabilization": False, "aspect_16x9": True}
        r = api.post("/jobs", headers=h, json={"job_id": "new-1", "camera_id": 7, "fps": 30, "params": params})
        assert r.status_code == 200, r.text
        assert r.json()["params"] == params
        assert api.get("/jobs", headers=h).json()[0]["params"] == params

    def test_沒帶參數的舊寫法照常建立(self, api, jobs_db, people, auth_headers):
        h = auth_headers(people["owner"])
        r = api.post("/jobs", headers=h, json={"job_id": "old-1", "camera_id": 7, "fps": 30})
        assert r.status_code == 200 and r.json()["params"] is None

    def test_資料表裡的壞內容當作沒有(self, api, jobs_db, people, auth_headers):
        jobs_db.add(TimelapsJob(user_id=people["owner"].id, job_id="bad-1", status="failed", params="{壞掉"))
        jobs_db.commit()
        r = api.get("/jobs", headers=auth_headers(people["owner"]))
        assert r.status_code == 200 and r.json()[0]["params"] is None
