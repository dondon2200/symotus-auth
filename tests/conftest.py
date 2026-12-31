"""測試用 fixture。

兩個必要的繞道：
1. models.py 有 PostgreSQL 專屬的 ARRAY 欄位，sqlite 建不起來，所以只建本功能用到的四張表。
2. main.py 的 startup event 會 create_all + ALTER TABLE，在 sqlite 上會炸，所以自組最小 app。
"""
import os
import pathlib
import sys

# config.py 以環境變數初始化 Settings，必須在任何專案模組 import 之前設好
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
TEST_DB = pathlib.Path(__file__).resolve().parent / "test_auth.db"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"
os.environ["JWT_SECRET"] = "test-secret-for-pytest-only"
TEST_DB.unlink(missing_ok=True)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from database import SessionLocal, engine
from models import (
    User, RefreshToken, AuditLog, CameraAccess,
    BillingPlanV2, BillingSubscriptionV2, BillingBill, BillingPaymentReport,
    BillingPaymentReportBill, BillingPaymentReceipt, BillingSetting,
    TimelapsJob, UserLineAccount, LineBindCode, LineBindSession, Organization, OrgJobRole, OrgJobRoleAction, JobRolePermission,
    CameraOwnership, CameraGrant, GuestGrant, ResellerCustomer, CameraNotifyPref, CameraServiceHold,
)
from auth import hash_password, create_access_token
from permissions.writes import ensure_org
from routers.auth import router as auth_router
from routers.line_bind import router as line_bind_router

_TABLES = [
    User.__table__, RefreshToken.__table__, AuditLog.__table__, CameraAccess.__table__,
    BillingPlanV2.__table__, BillingSubscriptionV2.__table__, BillingBill.__table__,
    BillingPaymentReport.__table__, BillingPaymentReportBill.__table__, BillingPaymentReceipt.__table__,
    BillingSetting.__table__,
    TimelapsJob.__table__, UserLineAccount.__table__, LineBindCode.__table__, LineBindSession.__table__,
    Organization.__table__, OrgJobRole.__table__, OrgJobRoleAction.__table__, JobRolePermission.__table__,
    CameraOwnership.__table__, CameraGrant.__table__, GuestGrant.__table__, ResellerCustomer.__table__,
    CameraNotifyPref.__table__, CameraServiceHold.__table__,
]


@pytest.fixture(autouse=True)
def _reset_billing_lock_cache():
    """鎖定狀態有 10 秒程序內快取；每個測試的 DB 都是新的，不清會讀到上一個測試的結果。"""
    from services.billing_v2 import invalidate_lock_cache
    from permissions.org_roles import invalidate_cache as _invalidate_org_roles
    invalidate_lock_cache()
    _invalidate_org_roles()
    yield
    invalidate_lock_cache()
    _invalidate_org_roles()


@pytest.fixture(autouse=True)
def hold_calls(monkeypatch):
    """攔下所有送往 Camera Backend 的停拍／恢復，回傳紀錄；`hold_calls.error` 設成 ERR_* 可模擬失敗。"""
    from services import service_hold

    class Calls(list):
        error = None

    calls = Calls()

    async def fake_put(camera_id, subscription_id, hold, restore_ftp_server):
        calls.append((camera_id, hold) if restore_ftp_server is None else (camera_id, hold, restore_ftp_server))
        return calls.error

    monkeypatch.setattr(service_hold, "_put", fake_put)
    service_hold._locks.clear()
    return calls


@pytest.fixture()
def db():
    for t in _TABLES:
        t.drop(bind=engine, checkfirst=True)
    for t in _TABLES:
        t.create(bind=engine, checkfirst=True)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def app():
    a = FastAPI()
    a.include_router(auth_router)
    a.include_router(line_bind_router)
    return a


@pytest.fixture()
def client(app, db):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def make_user(db):
    def _make(username, email, password=None, role="end_user"):
        user = User(
            username=username,
            email=email,
            full_name=None,
            hashed_password=hash_password(password) if password else None,
            role=role,
            is_active=True,
        )
        db.add(user)
        db.flush()
        ensure_org(db, user)   # 正式的建帳路徑都會做這一步
        db.commit()
        db.refresh(user)
        return user
    return _make


@pytest.fixture()
def auth_headers(db):
    def _headers(user):
        return {"Authorization": f"Bearer {create_access_token(user, db)}"}
    return _headers


@pytest.fixture()
def anyio_backend():
    return "asyncio"
