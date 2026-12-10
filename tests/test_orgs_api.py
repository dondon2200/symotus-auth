"""子專案 4A：/orgs API。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import permissions.settings as ps
import permissions.sync
from auth import create_access_token
from database import get_db
from models import CameraGrant, CameraOwnership, Organization, OrgJobRole, ResellerCustomer, User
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


def _roles(env, org, who):
    return env["c"].get(f"/orgs/{org.id}/job-roles", headers=env["hdr"](env[who]))


def test_list_job_roles(env):
    body = _roles(env, env["rs"], "rmgr").json()
    assert body["tier"] == "reseller" and body["forbidden"] == ["engineering"]
    names = [r["name"] for r in body["roles"]]
    assert names == ["管理員", "業務", "技術安裝"]
    mgr = body["roles"][0]
    assert mgr["member_count"] == 1 and mgr["locked"] is False and "roles" in mgr["actions"]


def test_reseller_can_list_customer_roles_for_member_dropdown(env):
    assert _roles(env, env["eu"], "rmgr").status_code == 200
    assert _roles(env, env["other"], "rmgr").status_code == 403


def test_create_role_copy(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    inst = next(r for r in _roles(env, rs, "rmgr").json()["roles"] if r["name"] == "技術安裝")
    r = c.post(f"/orgs/{rs.id}/job-roles", json={"name": "巡檢員", "copy_from_id": inst["id"]}, headers=h(env["rmgr"]))
    assert r.status_code == 201 and set(r.json()["actions"]) == set(inst["actions"])
    dup = c.post(f"/orgs/{rs.id}/job-roles", json={"name": "巡檢員"}, headers=h(env["rmgr"]))
    assert dup.status_code == 400


def test_reseller_cannot_manage_customer_roles(env):
    r = env["c"].post(f"/orgs/{env['eu'].id}/job-roles", json={"name": "x"}, headers=env["hdr"](env["rmgr"]))
    assert r.status_code == 403


def test_platform_manages_reseller_roles(env):
    r = env["c"].post(f"/orgs/{env['rs'].id}/job-roles", json={"name": "平台代建"}, headers=env["hdr"](env["admin"]))
    assert r.status_code == 201


def test_patch_role_actions_no_escalation(env):
    c, h, eu = env["c"], env["hdr"], env["eu"]
    viewer = next(r for r in _roles(env, eu, "emgr").json()["roles"] if r["name"] == "唯讀")
    ok = c.patch(f"/orgs/{eu.id}/job-roles/{viewer['id']}", json={"actions": ["view", "stream", "download"]},
                 headers=h(env["emgr"]))
    assert ok.status_code == 200 and "download" in ok.json()["actions"]
    bad = c.patch(f"/orgs/{eu.id}/job-roles/{viewer['id']}", json={"actions": ["view", "device"]},
                  headers=h(env["emgr"]))
    assert bad.status_code == 400  # device 是客戶層級禁止的動作


def test_patch_role_escalation_blocked(env):
    """客戶組織的唯讀職務被加上 roles，但自己沒有 settings：不能替別的職務加上 settings。
    （暫時防護 4A I1：二房東組織不能放較小職務，改在客戶組織驗證同一條規則。）"""
    s, c, h, eu = env["s"], env["c"], env["hdr"], env["eu"]
    viewer = next(r for r in _roles(env, eu, "emgr").json()["roles"] if r["name"] == "唯讀")
    c.patch(f"/orgs/{eu.id}/job-roles/{viewer['id']}", json={"actions": viewer["actions"] + ["roles"]},
            headers=h(env["emgr"]))
    from permissions.org_roles import assign_member
    u = User(id=40, username="sales1", email="s1@x.com", role="end_user", is_active=True)
    s.add(u); s.flush(); assign_member(s, u, eu, s.get(OrgJobRole, viewer["id"])); s.commit()
    custom = c.post(f"/orgs/{eu.id}/job-roles", json={"name": "空白"}, headers=h(u)).json()
    r = c.patch(f"/orgs/{eu.id}/job-roles/{custom['id']}", json={"actions": ["settings"]}, headers=h(u))
    assert r.status_code == 403


def test_delete_role_with_members_needs_move_to(env):
    s, c, h, rs = env["s"], env["c"], env["hdr"], env["eu"]
    roles = {r["name"]: r for r in _roles(env, rs, "emgr").json()["roles"]}
    from permissions.org_roles import assign_member
    u = User(id=41, username="inst1", email="i1@x.com", role="end_user", is_active=True)
    s.add(u); s.flush(); assign_member(s, u, rs, s.get(OrgJobRole, roles["唯讀"]["id"])); s.commit()
    r = c.delete(f"/orgs/{rs.id}/job-roles/{roles['唯讀']['id']}", headers=h(env["emgr"]))
    assert r.status_code == 400 and "1 位成員" in r.json()["detail"]
    r = c.delete(f"/orgs/{rs.id}/job-roles/{roles['唯讀']['id']}?move_to={roles['管理員']['id']}",
                 headers=h(env["emgr"]))
    assert r.status_code == 200 and r.json()["moved"] == 1


def test_role_of_other_org_is_404(env):
    rs_role = _roles(env, env["rs"], "admin").json()["roles"][1]
    r = env["c"].patch(f"/orgs/{env['eu'].id}/job-roles/{rs_role['id']}", json={"name": "x"},
                       headers=env["hdr"](env["admin"]))
    assert r.status_code == 404


def _role_id(env, org, name, who="admin"):
    return next(r["id"] for r in _roles(env, org, who).json()["roles"] if r["name"] == name)


def test_create_member_account(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    r = c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]), json={
        "username": "vip_installer01", "email": "Installer@Example.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, rs, "管理員")})
    assert r.status_code == 201
    u = env["s"].query(User).filter_by(username="vip_installer01").one()
    assert (u.org_id, u.role, u.email, u.is_active) == (rs.id, "reseller", "installer@example.com", True)
    assert u.camera_email is None


def test_create_member_duplicate_email_message(env):
    r = env["c"].post(f"/orgs/{env['rs'].id}/members", headers=env["hdr"](env["rmgr"]), json={
        "username": "new1", "email": "u3@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, env["rs"], "管理員")})
    assert r.status_code == 409 and "其他組織" in r.json()["detail"]


def test_create_member_short_password(env):
    r = env["c"].post(f"/orgs/{env['rs'].id}/members", headers=env["hdr"](env["rmgr"]), json={
        "username": "new2", "email": "n2@x.com", "password": "short",
        "job_role_id": _role_id(env, env["rs"], "管理員")})
    assert r.status_code == 400


def test_platform_member_copies_camera_binding(env):
    plat = env["plat"]
    r = env["c"].post(f"/orgs/{plat.id}/members", headers=env["hdr"](env["admin"]), json={
        "username": "ops1", "email": "ops1@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, plat, "系統管理員")})
    assert r.status_code == 201
    u = env["s"].query(User).filter_by(username="ops1").one()
    assert (u.role, u.camera_email, u.camera_user_id) == ("symotus_admin", "admin@timelapse.com", 1)


def test_reseller_adds_member_to_customer_org(env):
    eu = env["eu"]
    r = env["c"].post(f"/orgs/{eu.id}/members", headers=env["hdr"](env["rmgr"]), json={
        "username": "cust2", "email": "c2@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, eu, "唯讀", "rmgr")})
    assert r.status_code == 201
    r2 = env["c"].post(f"/orgs/{env['other'].id}/members", headers=env["hdr"](env["rmgr"]), json={
        "username": "cust3", "email": "c3@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, env["other"], "唯讀")})
    assert r2.status_code == 403


def test_change_member_role_and_last_manager_guard(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    eu = env["eu"]
    r = c.patch(f"/orgs/{eu.id}/members/3", json={"job_role_id": _role_id(env, eu, "唯讀")}, headers=h(env["admin"]))
    assert r.status_code == 400  # 唯一的管理員不能改成唯讀


def test_deactivate_and_activate(env):
    c, h, rs, s = env["c"], env["hdr"], env["eu"], env["s"]
    c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]), json={
        "username": "temp1", "email": "t1@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, rs, "唯讀")})
    uid = s.query(User).filter_by(username="temp1").one().id
    assert c.post(f"/orgs/{rs.id}/members/{uid}/deactivate", headers=h(env["rmgr"])).status_code == 200
    assert s.get(User, uid).is_active is False
    assert c.post(f"/orgs/{rs.id}/members/{uid}/activate", headers=h(env["rmgr"])).status_code == 200
    assert s.get(User, uid).is_active is True
    assert c.post(f"/orgs/{rs.id}/members/3/deactivate", headers=h(env["rmgr"])).status_code == 400


def test_member_of_other_org_is_404(env):
    r = env["c"].post(f"/orgs/{env['rs'].id}/members/3/deactivate", headers=env["hdr"](env["admin"]))
    assert r.status_code == 404


def test_transfer_platform_only(env):
    c, h, s = env["c"], env["hdr"], env["s"]
    c.post(f"/orgs/{env['rs'].id}/members", headers=h(env["rmgr"]), json={
        "username": "mover", "email": "mv@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, env["rs"], "管理員")})
    uid = s.query(User).filter_by(username="mover").one().id
    body = {"job_role_id": _role_id(env, env["eu"], "唯讀")}
    assert c.post(f"/orgs/{env['eu'].id}/members/{uid}/transfer", json=body, headers=h(env["rmgr"])).status_code == 403
    r = c.post(f"/orgs/{env['eu'].id}/members/{uid}/transfer", json=body, headers=h(env["admin"]))
    assert r.status_code == 200
    u = s.get(User, uid)
    assert (u.org_id, u.role) == (env["eu"].id, "end_user")


def _plat_member(env, username):
    """平台組織裡已綁 Camera Backend 的成員（技術維護）。"""
    plat = env["plat"]
    r = env["c"].post(f"/orgs/{plat.id}/members", headers=env["hdr"](env["admin"]), json={
        "username": username, "email": f"{username}@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, plat, "系統管理員")})
    assert r.status_code == 201
    return env["s"].query(User).filter_by(username=username).one().id


def test_transfer_out_of_platform_clears_camera_binding(env):
    c, h, s, rs = env["c"], env["hdr"], env["s"], env["rs"]
    uid = _plat_member(env, "exops")
    assert s.get(User, uid).camera_email == "admin@timelapse.com"
    r = c.post(f"/orgs/{rs.id}/members/{uid}/transfer", json={"job_role_id": _role_id(env, rs, "管理員")},
               headers=h(env["admin"]))
    assert r.status_code == 200
    u = s.get(User, uid)
    assert (u.org_id, u.camera_email, u.camera_user_id) == (rs.id, None, None)


def test_transfer_into_platform_copies_camera_binding(env):
    c, h, s, plat = env["c"], env["hdr"], env["s"], env["plat"]
    c.post(f"/orgs/{env['rs'].id}/members", headers=h(env["rmgr"]), json={
        "username": "joiner", "email": "jn@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, env["rs"], "管理員")})
    uid = s.query(User).filter_by(username="joiner").one().id
    assert s.get(User, uid).camera_email is None
    r = c.post(f"/orgs/{plat.id}/members/{uid}/transfer", json={"job_role_id": _role_id(env, plat, "系統管理員")},
               headers=h(env["admin"]))
    assert r.status_code == 200
    u = s.get(User, uid)
    assert (u.role, u.camera_email, u.camera_user_id) == ("symotus_admin", "admin@timelapse.com", 1)


def test_transfer_between_non_platform_orgs_keeps_camera_binding(env):
    """平台把 reseller 成員移到另一個 reseller 組織，不能清掉他自己的 Camera Backend 綁定。"""
    c, h, s, rs = env["c"], env["hdr"], env["s"], env["rs"]
    rs2 = create_org(s, "AnotherReseller", "reseller"); s.commit()
    c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]), json={
        "username": "rmover", "email": "rm@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, rs, "管理員")})
    u = s.query(User).filter_by(username="rmover").one()
    u.camera_email, u.camera_user_id = "r@x.com", 55; s.commit()
    r = c.post(f"/orgs/{rs2.id}/members/{u.id}/transfer", json={"job_role_id": _role_id(env, rs2, "管理員")},
               headers=h(env["admin"]))
    assert r.status_code == 200
    u = s.get(User, u.id)
    assert (u.org_id, u.camera_email, u.camera_user_id) == (rs2.id, "r@x.com", 55)


def test_deactivate_revokes_refresh_tokens(env):
    from datetime import datetime, timedelta
    from models import RefreshToken
    c, h, s, rs = env["c"], env["hdr"], env["s"], env["rs"]
    c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]), json={
        "username": "tok1", "email": "tok1@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, rs, "管理員")})
    uid = s.query(User).filter_by(username="tok1").one().id
    s.add_all([RefreshToken(user_id=uid, token=f"t{i}", expires_at=datetime.utcnow() + timedelta(days=1),
                            revoked=False) for i in range(2)]); s.commit()
    assert c.post(f"/orgs/{rs.id}/members/{uid}/deactivate", headers=h(env["rmgr"])).status_code == 200
    s.expire_all()
    rows = s.query(RefreshToken).filter_by(user_id=uid).all()
    assert len(rows) == 2 and all(t.revoked for t in rows)


def _members_actor(env):
    """客戶「唯讀」被加上 members：能管成員，但權限比「管理員」小。
    （暫時防護 4A I1：二房東組織不能放較小職務，改在客戶組織驗證越權規則。）"""
    s, c, h, eu = env["s"], env["c"], env["hdr"], env["eu"]
    viewer = next(r for r in _roles(env, eu, "emgr").json()["roles"] if r["name"] == "唯讀")
    c.patch(f"/orgs/{eu.id}/job-roles/{viewer['id']}", json={"actions": viewer["actions"] + ["members"]},
            headers=h(env["emgr"]))
    from permissions.org_roles import assign_member
    u = User(id=41, username="sales2", email="s2@x.com", role="end_user", is_active=True)
    s.add(u); s.flush(); assign_member(s, u, eu, s.get(OrgJobRole, viewer["id"])); s.commit()
    return u, viewer


def test_member_role_escalation_blocked(env):
    c, h, s, rs = env["c"], env["hdr"], env["s"], env["eu"]
    u, sales = _members_actor(env)
    mgr_role = next(r for r in _roles(env, rs, "emgr").json()["roles"] if r["name"] == "管理員")
    r = c.post(f"/orgs/{rs.id}/members", headers=h(u), json={
        "username": "esc1", "email": "esc1@x.com", "password": "Kx7p2Qm9tR", "job_role_id": mgr_role["id"]})
    assert r.status_code == 403
    r2 = c.patch(f"/orgs/{rs.id}/members/{u.id}", json={"job_role_id": mgr_role["id"]}, headers=h(u))
    assert r2.status_code == 403
    ok = c.post(f"/orgs/{rs.id}/members", headers=h(u), json={
        "username": "esc2", "email": "esc2@x.com", "password": "Kx7p2Qm9tR", "job_role_id": sales["id"]})
    assert ok.status_code == 201


def test_org_invite_create_list_revoke(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    r = c.post(f"/orgs/{rs.id}/invites", json={"job_role_id": _role_id(env, rs, "管理員")}, headers=h(env["rmgr"]))
    assert r.status_code == 201
    inv = r.json()
    assert inv["invite_url"].endswith(f"/invite/{inv['token']}") and inv["job_role_name"] == "管理員"
    assert [i["token"] for i in c.get(f"/orgs/{rs.id}/invites", headers=h(env["rmgr"])).json()] == [inv["token"]]
    assert c.delete(f"/orgs/{rs.id}/invites/{inv['token']}", headers=h(env["rmgr"])).status_code == 200
    assert c.get(f"/orgs/{rs.id}/invites", headers=h(env["rmgr"])).json() == []


def test_org_invite_rejects_bad_expiry_and_escalation(env):
    c, h, plat = env["c"], env["hdr"], env["plat"]
    r = c.post(f"/orgs/{env['rs'].id}/invites", json={"job_role_id": _role_id(env, env["rs"], "管理員"),
                                                      "expires_hours": 0}, headers=h(env["rmgr"]))
    assert r.status_code == 400
    r = c.post(f"/orgs/{plat.id}/invites", json={"job_role_id": _role_id(env, plat, "系統管理員")},
               headers=h(env["rmgr"]))
    assert r.status_code == 403


def test_ownership_assign_and_back_to_platform(env):
    c, h, s = env["c"], env["hdr"], env["s"]
    assert c.put("/camera-ownership/72", json={"reseller_org_id": env["rs"].id}, headers=h(env["rmgr"])).status_code == 403
    r = c.put("/camera-ownership/72", json={"reseller_org_id": env["rs"].id}, headers=h(env["admin"]))
    assert r.status_code == 200
    row = s.get(CameraOwnership, 72)
    assert (row.reseller_org_id, row.source) == (env["rs"].id, "manual")
    c.put("/camera-ownership/72", json={"reseller_org_id": None}, headers=h(env["admin"]))
    assert s.get(CameraOwnership, 72).reseller_org_id is None
    bad = c.put("/camera-ownership/72", json={"reseller_org_id": env["eu"].id}, headers=h(env["admin"]))
    assert bad.status_code == 400


def test_reseller_grants_owned_camera_to_customer(env):
    c, h, s = env["c"], env["hdr"], env["s"]
    c.put("/camera-ownership/87", json={"reseller_org_id": env["rs"].id}, headers=h(env["admin"]))
    r = c.post(f"/orgs/{env['eu'].id}/grants", json={"camera_id": 87, "level": "photos_stream"}, headers=h(env["rmgr"]))
    assert r.status_code == 201
    g = s.query(CameraGrant).filter_by(camera_id=87, org_id=env["eu"].id, revoked_at=None).one()
    assert (g.source, g.granted_by_org_id) == ("manual", env["rs"].id)
    denied = c.post(f"/orgs/{env['other'].id}/grants", json={"camera_id": 87, "level": "full"}, headers=h(env["rmgr"]))
    assert denied.status_code == 403
    assert c.delete(f"/orgs/{env['eu'].id}/grants/{g.id}", headers=h(env["rmgr"])).status_code == 200
    assert s.get(CameraGrant, g.id).revoked_at is not None


def test_customer_link_platform_only_and_blocked_by_active_grants(env):
    c, h = env["c"], env["hdr"]
    rs, other = env["rs"], env["other"]
    assert c.post(f"/orgs/{rs.id}/customers/{other.id}", headers=h(env["rmgr"])).status_code == 403
    assert c.post(f"/orgs/{rs.id}/customers/{other.id}", headers=h(env["admin"])).status_code == 201
    c.put("/camera-ownership/90", json={"reseller_org_id": rs.id}, headers=h(env["admin"]))
    c.post(f"/orgs/{other.id}/grants", json={"camera_id": 90, "level": "full"}, headers=h(env["rmgr"]))
    r = c.delete(f"/orgs/{rs.id}/customers/{other.id}", headers=h(env["admin"]))
    assert r.status_code == 400 and "撤銷" in r.json()["detail"]


def test_removed_customer_not_restored_by_sync(env):
    """舊表有 reseller→end_user 的 camera_access：API 撤銷授權並移除客戶關係後，同步不能把客戶關係補回來。"""
    from permissions.sync import reconcile
    from tests.perm_helpers import add_access
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    add_access(s, 95, env["rmgr"], env["rmgr"].id, "full")      # 二房東自我配對 95
    add_access(s, 95, env["emgr"], env["rmgr"].id, "full")      # 二房東授權 95 給客戶
    reconcile(s)
    g = s.query(CameraGrant).filter_by(camera_id=95, org_id=eu.id, revoked_at=None).one()
    assert g.source == "sync"
    assert c.delete(f"/orgs/{eu.id}/grants/{g.id}", headers=h(env["rmgr"])).status_code == 200
    assert c.delete(f"/orgs/{rs.id}/customers/{eu.id}", headers=h(env["admin"])).status_code == 200
    reconcile(s)
    assert s.query(ResellerCustomer).filter_by(reseller_org_id=rs.id, end_user_org_id=eu.id).first() is None


@pytest.mark.parametrize("new_owner", ["other_reseller", "platform"])
def test_ownership_change_revokes_old_reseller_grants(env, new_owner):
    """換負責二房東（或收回平台直營）時，舊二房東發出的授權一律撤銷，客戶不再看得到。"""
    from permissions.engine import can
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    rs2 = create_org(s, "NewReseller", "reseller"); s.commit()
    c.put("/camera-ownership/96", json={"reseller_org_id": rs.id}, headers=h(env["admin"]))
    gid = c.post(f"/orgs/{eu.id}/grants", json={"camera_id": 96, "level": "full"},
                 headers=h(env["rmgr"])).json()["id"]
    assert can(s, env["emgr"], "view", 96).allowed
    target = rs2.id if new_owner == "other_reseller" else None
    r = c.put("/camera-ownership/96", json={"reseller_org_id": target}, headers=h(env["admin"]))
    assert r.status_code == 200 and r.json()["revoked_grants"] == 1
    s.expire_all()
    g = s.get(CameraGrant, gid)
    assert g.revoked_at is not None and g.revoke_reason == "ownership_changed" and g.source == "manual"
    assert not can(s, env["emgr"], "view", 96).allowed


def test_ownership_change_keeps_platform_grants(env):
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    gid = c.post(f"/orgs/{eu.id}/grants", json={"camera_id": 97, "level": "full"},
                 headers=h(env["admin"])).json()["id"]
    r = c.put("/camera-ownership/97", json={"reseller_org_id": rs.id}, headers=h(env["admin"]))
    assert r.status_code == 200 and r.json()["revoked_grants"] == 0
    assert s.get(CameraGrant, gid).revoked_at is None


def test_grant_refused_for_locked_camera(env):
    """計費鎖定的相機，二房東不能再授權出去（平台管理員豁免）。"""
    from datetime import date
    from models import BillingPlanV2, BillingSubscriptionV2
    from services.billing_v2 import invalidate_lock_cache
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    c.put("/camera-ownership/98", json={"reseller_org_id": rs.id}, headers=h(env["admin"]))
    plan = BillingPlanV2(name="月", term="monthly", cycle="monthly", price=1)
    s.add(plan); s.commit()
    s.add(BillingSubscriptionV2(
        camera_id=98, camera_name="cam", camera_serial="SER98", customer_id=env["rmgr"].id, plan_id=plan.id,
        plan_name="月", term="monthly", cycle="monthly", price=1, start_date=date(2026, 8, 1),
        anchor_day=1, term_start=date(2026, 8, 1), status="suspended"))
    s.commit()
    invalidate_lock_cache()
    try:
        r = c.post(f"/orgs/{eu.id}/grants", json={"camera_id": 98, "level": "full"}, headers=h(env["rmgr"]))
        assert r.status_code == 403 and r.json()["detail"]["code"] == "CAMERA_LOCKED"
        ok = c.post(f"/orgs/{eu.id}/grants", json={"camera_id": 98, "level": "full"}, headers=h(env["admin"]))
        assert ok.status_code == 201
    finally:
        invalidate_lock_cache()


def test_effective_permissions(env):
    c, h = env["c"], env["hdr"]
    c.put("/camera-ownership/87", json={"reseller_org_id": env["rs"].id}, headers=h(env["admin"]))
    c.post(f"/orgs/{env['eu'].id}/grants", json={"camera_id": 87, "level": "photos_stream"}, headers=h(env["rmgr"]))
    body = c.get(f"/orgs/{env['eu'].id}/members/3/effective", headers=h(env["rmgr"])).json()
    assert body["all_cameras"] is False
    assert body["cameras"] == [{"camera_id": 87, "relation": "customer",
                                "actions": ["view", "stream", "download", "timelapse", "link"]}]
    plat = c.get(f"/orgs/{env['plat'].id}/members/1/effective", headers=h(env["admin"])).json()
    assert plat["all_cameras"] is True and "engineering" in plat["actions"]


def test_effective_self_and_forbidden(env):
    c, h = env["c"], env["hdr"]
    assert c.get(f"/orgs/{env['eu'].id}/members/3/effective", headers=h(env["emgr"])).status_code == 200
    assert c.get(f"/orgs/{env['plat'].id}/members/1/effective", headers=h(env["rmgr"])).status_code == 403


def test_camera_overview(env):
    c, h = env["c"], env["hdr"]
    c.put("/camera-ownership/87", json={"reseller_org_id": env["rs"].id}, headers=h(env["admin"]))
    c.post(f"/orgs/{env['eu'].id}/grants", json={"camera_id": 87, "level": "full"}, headers=h(env["rmgr"]))
    body = c.get("/camera-overview", headers=h(env["admin"])).json()
    cam = next(x for x in body["cameras"] if x["camera_id"] == 87)
    assert cam["owner_org_id"] == env["rs"].id and cam["owner_source"] == "manual"
    assert cam["grants"] == [{"org_id": env["eu"].id, "level": "full", "source": "manual",
                              "granted_by_org_id": env["rs"].id}]
    assert cam["guest_count"] == 0
    assert body["orgs"][str(env["rs"].id)]["name"] == "Customervip"
    assert c.get("/camera-overview", headers=h(env["rmgr"])).status_code == 403


# ───────────── 最終審查修補（I2／M1／M2） ─────────────

def _eu_member(env, org, username, role_name="唯讀", who="admin"):
    r = env["c"].post(f"/orgs/{org.id}/members", headers=env["hdr"](env[who]), json={
        "username": username, "email": f"{username}@x.com", "password": "Kx7p2Qm9tR",
        "job_role_id": _role_id(env, org, role_name)})
    assert r.status_code == 201, r.text
    return env["s"].query(User).filter_by(username=username).one()


def test_transfer_clears_reseller_id_and_sync_adds_no_customer(env):
    """I2a：客戶組織之間移動 end_user，舊 reseller_id 要清掉，同步不能替 (舊二房東, 新組織) 補客戶關係。"""
    from permissions.sync import reconcile
    s, c, h, rs, eu, other = env["s"], env["c"], env["hdr"], env["rs"], env["eu"], env["other"]
    u = _eu_member(env, eu, "eumover")
    u.reseller_id = env["rmgr"].id; s.commit()
    r = c.post(f"/orgs/{other.id}/members/{u.id}/transfer", json={"job_role_id": _role_id(env, other, "管理員")},
               headers=h(env["admin"]))
    assert r.status_code == 200, r.text
    s.expire_all()
    assert s.get(User, u.id).reseller_id is None
    reconcile(s)
    assert s.query(ResellerCustomer).filter_by(reseller_org_id=rs.id, end_user_org_id=other.id).first() is None


@pytest.mark.parametrize("side", ["grantee", "granter"])
def test_transfer_refused_when_account_has_direct_camera_access(env, side):
    """I2b：帳號還有非連結的 camera_access（被授權或授權別人），搬移會讓同步把授權／歸屬一起帶走 → 400。"""
    from tests.perm_helpers import add_access
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    u = _eu_member(env, rs, "accmover", "管理員", who="rmgr")
    if side == "grantee":
        add_access(s, 60, u, env["rmgr"].id, "full")
    else:
        add_access(s, 61, env["emgr"], u.id, "full")
    r = c.post(f"/orgs/{eu.id}/members/{u.id}/transfer", json={"job_role_id": _role_id(env, eu, "唯讀")},
               headers=h(env["admin"]))
    assert r.status_code == 400 and "分享" in r.json()["detail"]
    s.expire_all()
    assert s.get(User, u.id).org_id == rs.id


def test_transfer_allowed_with_only_link_camera_access(env):
    """I2b：只有邀請連結來源的 camera_access 不擋（同步把它當訪客，不跟組織走）。"""
    from models import CameraInvitation
    from tests.perm_helpers import add_access
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    u = _eu_member(env, rs, "linkmover", "管理員", who="rmgr")
    inv = CameraInvitation(camera_id=62, inviter_id=env["rmgr"].id, token="lnk62", permission_level="stream_only")
    s.add(inv); s.commit()
    add_access(s, 62, u, env["rmgr"].id, "stream_only", invitation_id=inv.id)
    r = c.post(f"/orgs/{eu.id}/members/{u.id}/transfer", json={"job_role_id": _role_id(env, eu, "唯讀")},
               headers=h(env["admin"]))
    assert r.status_code == 200, r.text


def test_transfer_revokes_refresh_tokens_only_when_tier_changes(env):
    """I2c：組織層級改變時撤銷 refresh token；同層級之間移動不撤銷。"""
    from datetime import datetime, timedelta
    from models import RefreshToken
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    rs2 = create_org(s, "SameTier", "reseller"); s.commit()
    same = _eu_member(env, rs, "sametier", "管理員", who="rmgr")
    cross = _eu_member(env, rs, "crosstier", "管理員", who="rmgr")
    for u in (same, cross):
        s.add(RefreshToken(user_id=u.id, token=f"rt{u.id}", expires_at=datetime.utcnow() + timedelta(days=1),
                           revoked=False))
    s.commit()
    assert c.post(f"/orgs/{rs2.id}/members/{same.id}/transfer", json={"job_role_id": _role_id(env, rs2, "管理員")},
                  headers=h(env["admin"])).status_code == 200
    assert c.post(f"/orgs/{eu.id}/members/{cross.id}/transfer", json={"job_role_id": _role_id(env, eu, "唯讀")},
                  headers=h(env["admin"])).status_code == 200
    s.expire_all()
    assert s.query(RefreshToken).filter_by(user_id=same.id).one().revoked is False
    assert s.query(RefreshToken).filter_by(user_id=cross.id).one().revoked is True


def test_org_detail_grants_hide_other_resellers_grants(env):
    """M1：二房東看客戶組織時，只看得到自己發出的授權；客戶看自己、平台看全部。"""
    s, c, h, rs, eu = env["s"], env["c"], env["hdr"], env["rs"], env["eu"]
    rs2 = create_org(s, "RivalReseller", "reseller")
    add_reseller_customer(s, rs2.id, eu.id); s.commit()
    add_org_member(s, 5, rs2, "reseller.manager")
    rival = s.get(User, 5)
    c.put("/camera-ownership/70", json={"reseller_org_id": rs.id}, headers=h(env["admin"]))
    c.put("/camera-ownership/71", json={"reseller_org_id": rs2.id}, headers=h(env["admin"]))
    assert c.post(f"/orgs/{eu.id}/grants", json={"camera_id": 70, "level": "full"},
                  headers=h(env["rmgr"])).status_code == 201
    assert c.post(f"/orgs/{eu.id}/grants", json={"camera_id": 71, "level": "full"},
                  headers=h(rival)).status_code == 201
    url = f"/orgs/{eu.id}"
    assert [g["camera_id"] for g in c.get(url, headers=h(env["rmgr"])).json()["grants"]] == [70]
    assert [g["camera_id"] for g in c.get(url, headers=h(rival)).json()["grants"]] == [71]
    assert [g["camera_id"] for g in c.get(url, headers=h(env["emgr"])).json()["grants"]] == [70, 71]
    assert [g["camera_id"] for g in c.get(url, headers=h(env["admin"])).json()["grants"]] == [70, 71]
    # 成員有效權限也一樣：二房東只看得到自己授權的相機
    eff = c.get(f"/orgs/{eu.id}/members/3/effective", headers=h(env["rmgr"])).json()
    assert [x["camera_id"] for x in eff["cameras"]] == [70]
    eff_plat = c.get(f"/orgs/{eu.id}/members/3/effective", headers=h(env["admin"])).json()
    assert [x["camera_id"] for x in eff_plat["cameras"]] == [70, 71]


def test_org_detail_members_need_members_permission(env):
    """M1：沒有該組織 members 權限的人看組織詳情，成員清單是空的（欄位仍在）。"""
    viewer = _eu_member(env, env["eu"], "euviewer")
    body = env["c"].get(f"/orgs/{env['eu'].id}", headers=env["hdr"](viewer)).json()
    assert body["members"] == []
    full = env["c"].get(f"/orgs/{env['eu'].id}", headers=env["hdr"](env["emgr"])).json()
    assert {m["username"] for m in full["members"]} == {"u3", "euviewer"}


def _limited_manager(env, org, username, uid, direct=False):
    """自訂職務 {members, view}：能管成員，但權限比管理員小。
    direct=True 時繞過指派防護直接寫欄位（暫時防護 4A I1 之後，平台／二房東組織無法正常指派較小職務）。"""
    from permissions.org_roles import assign_member, create_role, update_role
    s = env["s"]
    role = create_role(s, org, f"人事{uid}")
    update_role(s, role, actions=["members", "view"])
    legacy = {"admin": "symotus_admin", "reseller": "reseller", "end_user": "end_user"}[org.tier]
    u = User(id=uid, username=username, email=f"{username}@x.com", role=legacy, is_active=True)
    s.add(u); s.flush()
    if direct:
        u.org_id, u.job_role_id, u.job_role = org.id, role.id, None
    else:
        assign_member(s, u, org, role)
    s.commit()
    return u, role


def test_cannot_manage_stronger_member(env):
    """M2：不能停用、重新啟用或改職務給權限比自己大的成員。"""
    c, h, s, rs, plat = env["c"], env["hdr"], env["s"], env["eu"], env["plat"]  # rs 在此指客戶組織（暫時防護 4A I1）
    u, role = _limited_manager(env, rs, "hr1", 42)
    r = c.post(f"/orgs/{rs.id}/members/{env['emgr'].id}/deactivate", headers=h(u))
    assert r.status_code == 403 and r.json()["detail"] == "不能管理權限比自己大的成員"
    r = c.patch(f"/orgs/{rs.id}/members/{env['emgr'].id}", json={"job_role_id": role.id}, headers=h(u))
    assert r.status_code == 403
    env["emgr"].is_active = False; s.commit()
    assert c.post(f"/orgs/{rs.id}/members/{env['emgr'].id}/activate", headers=h(u)).status_code == 403
    env["emgr"].is_active = True; s.commit()
    # 平台：自訂職務不能動系統管理員
    pu, prole = _limited_manager(env, plat, "hr2", 43, direct=True)
    assert c.post(f"/orgs/{plat.id}/members/{env['admin'].id}/deactivate", headers=h(pu)).status_code == 403
    assert c.patch(f"/orgs/{plat.id}/members/{env['admin'].id}", json={"job_role_id": prole.id},
                   headers=h(pu)).status_code == 403
    # 權限不比自己大的成員可以管
    weak = _eu_member(env, rs, "weak1", "唯讀", who="emgr")
    weak_role = s.get(OrgJobRole, weak.job_role_id)
    org_roles.update_role(s, weak_role, actions=["view"]); s.commit()
    assert c.post(f"/orgs/{rs.id}/members/{weak.id}/deactivate", headers=h(u)).status_code == 200


def test_job_roles_list_has_assignable_flag(env):
    """職務清單每筆帶 assignable（暫時防護 4A I1，前端下拉用）。"""
    c, h, rs = env["c"], env["hdr"], env["rs"]
    body = c.get(f"/orgs/{rs.id}/job-roles", headers=h(env["admin"])).json()
    flags = {r["template_key"]: r["assignable"] for r in body["roles"]}
    assert flags == {"reseller.manager": True, "reseller.sales": False, "reseller.installer": False}


# ───────────── 子專案 4B-2：訪客清單與撤銷 ─────────────

def _guest(env, camera_id, username, *, with_org=False, invitation_id=9):
    from models import CameraAccess
    from permissions.writes import grant_guest
    s = env["s"]
    u = User(username=username, email=f"{username}@x.com", hashed_password="x", role="end_user",
             is_active=True, org_id=env["eu"].id if with_org else None)
    s.add(u); s.flush()
    s.add(CameraAccess(camera_id=camera_id, user_id=u.id, granted_by=env["admin"].id,
                       permission_level="photos_stream", invitation_id=invitation_id))
    grant_guest(s, camera_id, u.id, "photos_stream", invitation_id)
    s.commit()
    return u


def test_list_camera_guests(env):
    c, h = env["c"], env["hdr"]
    g = _guest(env, 87, "guest1")
    r = c.get("/camera-overview/87/guests", headers=h(env["admin"]))
    assert r.status_code == 200
    assert [(x["user_id"], x["username"], x["level"], x["invitation_id"]) for x in r.json()] == \
        [(g.id, "guest1", "photos_stream", 9)]
    assert c.get("/camera-overview/87/guests", headers=h(env["rmgr"])).status_code == 403


def test_revoke_camera_guest_removes_link_rows_and_survives_sync(env):
    from models import CameraAccess, GuestGrant
    from permissions.sync import reconcile
    s, c, h = env["s"], env["c"], env["hdr"]
    g = _guest(env, 87, "guest2")
    r = c.delete(f"/camera-overview/87/guests/{g.id}", headers=h(env["admin"]))
    assert r.status_code == 200 and r.json() == {"ok": True, "removed_access_rows": 1}
    assert s.query(CameraAccess).filter_by(camera_id=87, user_id=g.id).count() == 0
    reconcile(s); s.commit()
    assert s.query(GuestGrant).filter(GuestGrant.camera_id == 87, GuestGrant.user_id == g.id,
                                      GuestGrant.revoked_at.is_(None)).count() == 0


def test_revoke_camera_guest_orgless_direct_row(env):
    from models import CameraAccess
    s, c, h = env["s"], env["c"], env["hdr"]
    g = _guest(env, 88, "guest3", invitation_id=None)  # 沒有組織的帳號＋直接分享列，也是訪客
    r = c.delete(f"/camera-overview/88/guests/{g.id}", headers=h(env["admin"]))
    assert r.status_code == 200 and r.json()["removed_access_rows"] == 1
    assert s.query(CameraAccess).filter_by(camera_id=88, user_id=g.id).count() == 0


def test_revoke_camera_guest_404_and_403(env):
    c, h = env["c"], env["hdr"]
    g = _guest(env, 87, "guest4")
    assert c.delete(f"/camera-overview/87/guests/{g.id}", headers=h(env["rmgr"])).status_code == 403
    assert c.delete("/camera-overview/87/guests/99999", headers=h(env["admin"])).status_code == 404


def test_revoke_camera_guest_requires_grant_action(env):
    """平台成員但職務沒有 grant（維運）：可以看訪客清單，不能撤銷。"""
    from models import CameraAccess
    s, c, h = env["s"], env["c"], env["hdr"]
    maint = add_org_member(s, 9, env["plat"], "admin.maintenance")
    g = _guest(env, 87, "guest5")
    assert c.get("/camera-overview/87/guests", headers=h(maint)).status_code == 200
    r = c.delete(f"/camera-overview/87/guests/{g.id}", headers=h(maint))
    assert r.status_code == 403
    assert s.query(CameraAccess).filter_by(camera_id=87, user_id=g.id).count() == 1


def test_revoke_camera_guest_with_org_keeps_direct_rows(env):
    from models import CameraAccess
    s, c, h = env["s"], env["c"], env["hdr"]
    g = _guest(env, 87, "guest5", with_org=True)
    a = s.query(CameraAccess).filter_by(camera_id=87, user_id=g.id).one()
    a.invitation_id = 0  # 直接分享列（屬組織授權），不是訪客來源；訪客授權另外存在
    s.commit()
    r = c.delete(f"/camera-overview/87/guests/{g.id}", headers=h(env["admin"]))
    assert r.status_code == 200 and r.json()["removed_access_rows"] == 0
    assert s.query(CameraAccess).filter_by(camera_id=87, user_id=g.id).count() == 1


@pytest.mark.parametrize("with_org", [False, True])
def test_revoke_camera_guest_keeps_self_grant_rows(env, with_org):
    from models import CameraAccess
    s, c, h = env["s"], env["c"], env["hdr"]
    g = _guest(env, 87, f"guest6{with_org}", with_org=with_org)
    a = s.query(CameraAccess).filter_by(camera_id=87, user_id=g.id).one()
    a.granted_by = g.id  # 自我授權列：同步不當訪客來源，撤銷時不能刪
    s.commit()
    r = c.delete(f"/camera-overview/87/guests/{g.id}", headers=h(env["admin"]))
    assert r.status_code == 200 and r.json()["removed_access_rows"] == 0
    assert s.query(CameraAccess).filter_by(camera_id=87, user_id=g.id).count() == 1


def test_revoke_camera_guest_writes_audit_and_own_403_message(env):
    from models import AuditLog
    s, c, h = env["s"], env["c"], env["hdr"]
    g = _guest(env, 87, "guest7")
    assert c.delete(f"/camera-overview/87/guests/{g.id}", headers=h(env["rmgr"])).json()["detail"] \
        == "只有平台成員可以撤銷訪客"
    assert c.delete(f"/camera-overview/87/guests/{g.id}", headers=h(env["admin"])).status_code == 200
    row = s.query(AuditLog).filter_by(action="guest.revoke").one()
    assert (row.actor_id, row.target_type, row.target_id) == (env["admin"].id, "camera", 87)
    assert f"user={g.id}" in row.detail
