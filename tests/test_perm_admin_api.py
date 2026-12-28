"""權限維護 API 與 JWT claim。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
import jwt

from auth import create_access_token
from config import settings
from database import get_db
from models import Organization
from routers.permission_admin import router
from tests.perm_helpers import make_factory, add_user, add_access


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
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


def test_jwt_has_org_claims(env):
    s = env["s"]
    s.add(Organization(id=50, name="甲", tier="reseller", status="active")); s.commit()
    env["reseller"].org_id, env["reseller"].job_role = 50, "reseller.manager"; s.commit()
    payload = jwt.decode(create_access_token(env["reseller"], s), settings.JWT_SECRET,
                         algorithms=[settings.JWT_ALGORITHM])
    assert (payload["org_id"], payload["job_role"]) == (50, "reseller.manager")


# ── 清掉已刪除相機的殘留（purge-deleted-cameras）──────────────────────────
def _seed_orphans(s, reseller):
    from models import CameraGrant, CameraOwnership, GuestGrant
    from permissions.writes import (add_reseller_customer, create_org, grant_camera, grant_guest,
                                    set_ownership)
    org = create_org(s, "甲代理", "reseller")
    eu = create_org(s, "營造廠", "end_user")
    add_reseller_customer(s, org.id, eu.id)
    for cam in (7, 87):
        set_ownership(s, cam, org.id)
        grant_camera(s, cam, eu.id, org.id, "full")
        grant_guest(s, cam, reseller.id, "stream_only")
        add_access(s, cam, reseller, reseller.id)
    s.commit()
    return CameraOwnership, CameraGrant, GuestGrant


def _fake_list(monkeypatch, cams):
    import permissions.scope as scope

    async def fake():
        return cams
    monkeypatch.setattr(scope, "_fetch_camera_list", fake)


def test_purge_deleted_cameras_dry_run_changes_nothing(env, monkeypatch):
    s = env["s"]
    Own, _G, _GG = _seed_orphans(s, env["reseller"])
    _fake_list(monkeypatch, [{"id": 7}])
    r = env["c"].post("/admin/permissions/purge-deleted-cameras", headers=env["hdr"](env["admin"]))
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True and body["live_count"] == 1
    assert body["purged"] == [{"camera_id": 87, "ownership": 1, "grants": 1, "guests": 1, "accesses": 1}]
    s.expire_all()
    assert s.get(Own, 87) is not None


def test_purge_deleted_cameras_removes_only_missing(env, monkeypatch):
    from models import CameraAccess
    s = env["s"]
    Own, G, GG = _seed_orphans(s, env["reseller"])
    _fake_list(monkeypatch, [{"id": 7}])
    r = env["c"].post("/admin/permissions/purge-deleted-cameras?dry_run=false",
                      headers=env["hdr"](env["admin"]))
    assert r.status_code == 200
    s.expire_all()
    assert s.get(Own, 87) is None and s.get(Own, 7) is not None
    for M in (G, GG):
        assert s.query(M).filter(M.camera_id == 87, M.revoked_at.is_(None)).count() == 0
        assert s.query(M).filter(M.camera_id == 87).one().revoke_reason == "camera_deleted"
        assert s.query(M).filter(M.camera_id == 7, M.revoked_at.is_(None)).count() == 1
    assert [a.camera_id for a in s.query(CameraAccess).all()] == [7]


@pytest.mark.parametrize("cams", [None, []])
def test_purge_deleted_cameras_aborts_without_camera_list(env, monkeypatch, cams):
    s = env["s"]
    Own, _G, _GG = _seed_orphans(s, env["reseller"])
    _fake_list(monkeypatch, cams)
    r = env["c"].post("/admin/permissions/purge-deleted-cameras?dry_run=false",
                      headers=env["hdr"](env["admin"]))
    assert r.status_code == 502
    s.expire_all()
    assert s.get(Own, 87) is not None and s.get(Own, 7) is not None


def test_purge_deleted_cameras_admin_only(env):
    r = env["c"].post("/admin/permissions/purge-deleted-cameras", headers=env["hdr"](env["reseller"]))
    assert r.status_code == 403
