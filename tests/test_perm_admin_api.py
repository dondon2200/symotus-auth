"""管理 API、同步迴圈、JWT claim（子專案 2 Task 10）。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt

import permissions.settings as ps
import permissions.sync
from auth import create_access_token
from config import settings
from database import get_db
from models import PermissionDiff, Organization
from permissions.shadow import reset_throttle
from permissions.sync import sync_once
from routers.permission_admin import router
from tests.perm_helpers import make_factory, add_user, add_access


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    monkeypatch.setattr(permissions.sync, "sync_session_factory", factory)
    ps.invalidate(); reset_throttle()
    s = factory()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: s
    admin = add_user(s, 1, "symotus_admin")
    reseller = add_user(s, 2, "reseller")
    hdr = lambda u: {"Authorization": f"Bearer {create_access_token(u, s)}"}
    with TestClient(app) as c:
        yield dict(s=s, c=c, admin=admin, reseller=reseller, hdr=hdr, factory=factory)
    s.close()
    ps.invalidate()


def test_non_admin_forbidden(env):
    r = env["c"].get("/admin/permissions/engine", headers=env["hdr"](env["reseller"]))
    assert r.status_code == 403


def test_get_and_set_engine(env):
    c, h = env["c"], env["hdr"](env["admin"])
    assert c.get("/admin/permissions/engine", headers=h).json()["mode"] == "legacy"
    assert c.put("/admin/permissions/engine", json={"mode": "shadow"}, headers=h).status_code == 200
    assert c.get("/admin/permissions/engine", headers=h).json()["mode"] == "shadow"
    r = c.put("/admin/permissions/engine", json={"mode": "bogus"}, headers=h)
    assert r.status_code == 400


def test_diffs_filtered_by_kind(env):
    s = env["s"]
    s.add_all([
        PermissionDiff(user_id=2, camera_id=7, action="view", legacy_result="deny", new_result="allow", hits=1),
        PermissionDiff(user_id=2, camera_id=7, action="device", legacy_result="allow", new_result="deny", hits=3),
        PermissionDiff(user_id=2, camera_id=8, action="view", legacy_result="allow", new_result="error", hits=1),
    ])
    s.commit()
    c, h = env["c"], env["hdr"](env["admin"])
    assert [d["action"] for d in c.get("/admin/permissions/diffs?kind=looser", headers=h).json()] == ["view"]
    assert [d["action"] for d in c.get("/admin/permissions/diffs?kind=stricter", headers=h).json()] == ["device"]
    assert [d["camera_id"] for d in c.get("/admin/permissions/diffs?kind=error", headers=h).json()] == [8]
    assert c.get("/admin/permissions/diffs?kind=bogus", headers=h).status_code == 422


def test_sync_dry_run_writes_nothing(env):
    add_access(env["s"], 10, env["reseller"], env["reseller"].id)
    r = env["c"].post("/admin/permissions/sync?dry_run=true", headers=env["hdr"](env["admin"]))
    assert r.status_code == 200 and r.json()["orgs_created"] == 2
    env["s"].expire_all()
    assert env["s"].query(Organization).count() == 0


def test_visibility_endpoint(env):
    add_access(env["s"], 10, env["reseller"], env["reseller"].id)
    rows = env["c"].get("/admin/permissions/visibility", headers=env["hdr"](env["admin"])).json()
    assert rows == [{"user_id": 2, "username": "u2", "role": "reseller", "missing": [10], "extra": []}]


def test_sync_once_only_in_shadow_mode(env):
    add_access(env["s"], 10, env["reseller"], env["reseller"].id)
    assert sync_once() is None                       # legacy：不跑
    ps.set_engine_mode(env["s"], "shadow")
    report = sync_once()
    assert report is not None and report.orgs_created == 2


def test_jwt_has_org_claims(env):
    s = env["s"]
    s.add(Organization(id=50, name="甲", tier="reseller", status="active")); s.commit()
    env["reseller"].org_id, env["reseller"].job_role = 50, "reseller.manager"; s.commit()
    payload = jwt.decode(create_access_token(env["reseller"], s), settings.JWT_SECRET,
                         algorithms=[settings.JWT_ALGORITHM])
    assert (payload["org_id"], payload["job_role"]) == (50, "reseller.manager")


def test_sync_409_when_lock_held(env, monkeypatch):
    monkeypatch.setattr(permissions.sync, "_try_sync_lock", lambda db: False)
    r = env["c"].post("/admin/permissions/sync?dry_run=false", headers=env["hdr"](env["admin"]))
    assert r.status_code == 409
    env["s"].expire_all()
    assert env["s"].query(Organization).count() == 0
    from models import AuditLog
    assert env["s"].query(AuditLog).filter_by(action="permission.sync").count() == 0
