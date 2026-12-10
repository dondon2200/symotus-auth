"""子專案 4B-2：引擎模式多回切換時間與切換者。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import permissions.settings as ps
from auth import create_access_token
from database import get_db
from permissions.catalog import invalidate_role_actions_cache, seed_job_role_permissions
from permissions.writes import create_org
from routers.permission_admin import router
from tests.perm_helpers import add_org_member, make_factory


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    ps.invalidate(); invalidate_role_actions_cache()
    s = factory()
    seed_job_role_permissions(s)
    plat = create_org(s, "Symotus", "admin")
    admin = add_org_member(s, 1, plat, "admin.sysadmin")
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[get_db] = lambda: s
    with TestClient(app) as c:
        yield dict(s=s, c=c, admin=admin, hdr={"Authorization": f"Bearer {create_access_token(admin, s)}"})
    s.close(); ps.invalidate()


def test_engine_reports_who_and_when(env):
    c, h = env["c"], env["hdr"]
    assert c.put("/admin/permissions/engine", json={"mode": "shadow"}, headers=h).status_code == 200
    body = c.get("/admin/permissions/engine", headers=h).json()
    assert body["mode"] == "shadow"
    assert body["updated_by"] == env["admin"].id
    assert body["updated_by_name"] == env["admin"].username
    assert body["updated_at"]  # ISO 字串，無時區 UTC


def test_engine_without_row(env):
    body = env["c"].get("/admin/permissions/engine", headers=env["hdr"]).json()
    assert body["updated_at"] is None and body["updated_by"] is None and body["updated_by_name"] is None
