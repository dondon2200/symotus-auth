"""子專案 4A：/orgs API。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import permissions.settings as ps
import permissions.sync
from auth import create_access_token
from database import get_db
from models import Organization, OrgJobRole, ResellerCustomer, User
from permissions import org_roles
from permissions.catalog import invalidate_role_actions_cache, seed_job_role_permissions
from permissions.writes import add_reseller_customer, create_org
from routers.orgs import cam_router, router
from tests.perm_helpers import add_org_member, make_factory


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    monkeypatch.setattr(permissions.sync, "sync_session_factory", factory)
    ps.invalidate(); invalidate_role_actions_cache(); org_roles.invalidate_cache()
    s = factory()
    seed_job_role_permissions(s)
    plat = create_org(s, "Symotus", "admin")
    rs = create_org(s, "Customervip", "reseller")
    eu = create_org(s, "jimmy_enduser", "end_user")
    other = create_org(s, "testa", "end_user")
    add_reseller_customer(s, rs.id, eu.id); s.commit()
    admin = add_org_member(s, 1, plat, "admin.sysadmin", camera_email="admin@timelapse.com", camera_user_id=1)
    rmgr = add_org_member(s, 2, rs, "reseller.manager")
    emgr = add_org_member(s, 3, eu, "end_user.manager")
    app = FastAPI()
    app.include_router(router); app.include_router(cam_router)
    app.dependency_overrides[get_db] = lambda: s
    hdr = lambda u: {"Authorization": f"Bearer {create_access_token(u, s)}"}
    with TestClient(app) as c:
        yield dict(s=s, c=c, hdr=hdr, plat=plat, rs=rs, eu=eu, other=other,
                   admin=admin, rmgr=rmgr, emgr=emgr)
    s.close(); ps.invalidate()


def _ids(resp):
    return {o["id"] for o in resp.json()}


def test_list_orgs_visibility(env):
    c, h = env["c"], env["hdr"]
    assert _ids(c.get("/orgs", headers=h(env["admin"]))) == {env[k].id for k in ("plat", "rs", "eu", "other")}
    assert _ids(c.get("/orgs", headers=h(env["rmgr"]))) == {env["rs"].id, env["eu"].id}
    assert _ids(c.get("/orgs", headers=h(env["emgr"]))) == {env["eu"].id}


def test_list_orgs_counts(env):
    rows = {o["id"]: o for o in env["c"].get("/orgs", headers=env["hdr"](env["admin"])).json()}
    assert rows[env["rs"].id]["member_count"] == 1
    assert rows[env["rs"].id]["role_count"] == 3
    assert rows[env["rs"].id]["tier"] == "reseller"


def test_org_detail_and_404_for_invisible(env):
    c, h = env["c"], env["hdr"]
    body = c.get(f"/orgs/{env['eu'].id}", headers=h(env["rmgr"])).json()
    assert body["name"] == "jimmy_enduser"
    assert [m["username"] for m in body["members"]] == ["u3"]
    assert body["members"][0]["job_role_name"] == "管理員"
    assert body["resellers"] == [{"id": env["rs"].id, "name": "Customervip"}]
    assert c.get(f"/orgs/{env['other'].id}", headers=h(env["rmgr"])).status_code == 404


def test_create_org_by_platform(env):
    r = env["c"].post("/orgs", json={"name": "新代理商", "tier": "reseller"}, headers=env["hdr"](env["admin"]))
    assert r.status_code == 201
    oid = r.json()["id"]
    assert env["s"].query(OrgJobRole).filter_by(org_id=oid).count() == 3


def test_create_org_rejects_admin_tier(env):
    r = env["c"].post("/orgs", json={"name": "x", "tier": "admin"}, headers=env["hdr"](env["admin"]))
    assert r.status_code == 400


def test_reseller_creates_customer_org_linked(env):
    r = env["c"].post("/orgs", json={"name": "新客戶", "tier": "end_user"}, headers=env["hdr"](env["rmgr"]))
    assert r.status_code == 201
    assert env["s"].query(ResellerCustomer).filter_by(
        reseller_org_id=env["rs"].id, end_user_org_id=r.json()["id"]).first()
    r2 = env["c"].post("/orgs", json={"name": "x", "tier": "reseller"}, headers=env["hdr"](env["rmgr"]))
    assert r2.status_code == 403


def test_end_user_cannot_create_org(env):
    r = env["c"].post("/orgs", json={"name": "x", "tier": "end_user"}, headers=env["hdr"](env["emgr"]))
    assert r.status_code == 403


def test_patch_org_platform_only(env):
    c, h = env["c"], env["hdr"]
    assert c.patch(f"/orgs/{env['eu'].id}", json={"name": "改名"}, headers=h(env["rmgr"])).status_code == 403
    r = c.patch(f"/orgs/{env['eu'].id}", json={"name": "改名", "status": "disabled"}, headers=h(env["admin"]))
    assert r.status_code == 200 and r.json()["status"] == "disabled"
    assert c.patch(f"/orgs/{env['plat'].id}", json={"status": "disabled"}, headers=h(env["admin"])).status_code == 400


def test_org_detail_resellers_filtered_by_visibility(env):
    s, c, h = env["s"], env["c"], env["hdr"]
    rs2 = create_org(s, "OtherReseller", "reseller")
    add_reseller_customer(s, rs2.id, env["eu"].id); s.commit()
    add_org_member(s, 4, rs2, "reseller.manager")
    url = f"/orgs/{env['eu'].id}"
    mine = c.get(url, headers=h(env["rmgr"])).json()["resellers"]
    assert [r["id"] for r in mine] == [env["rs"].id]
    plat = c.get(url, headers=h(env["admin"])).json()["resellers"]
    assert {r["id"] for r in plat} == {env["rs"].id, rs2.id}


def test_org_detail_404_for_merged_org(env):
    s, c, h = env["s"], env["c"], env["hdr"]
    env["other"].merged_into_id = env["eu"].id
    s.commit()
    assert c.get(f"/orgs/{env['other'].id}", headers=h(env["admin"])).status_code == 404
