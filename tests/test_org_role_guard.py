"""暫時防護（子專案 4A I1）：平台與二房東組織只能指派具備完整管理權限的職務。舊閘門改走 engine 後整檔移除。"""
from models import OrgJobRole, User
from permissions import org_roles
from permissions.catalog import ALL_ACTIONS
from tests.test_orgs_api import _role_id, _roles, env  # noqa: F401  (env 是 fixture)


def _member_body(name, role_id):
    return {"username": name, "email": f"{name}@x.com", "password": "Kx7p2Qm9tR", "job_role_id": role_id}


def test_platform_org_rejects_restricted_role(env):
    c, h, plat = env["c"], env["hdr"], env["plat"]
    r = c.post(f"/orgs/{plat.id}/members", headers=h(env["admin"]),
               json=_member_body("plat_sales", _role_id(env, plat, "業務")))
    assert r.status_code == 400 and "完整管理權限" in r.json()["detail"]


def test_reseller_org_rejects_installer(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    r = c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]),
               json=_member_body("rs_inst", _role_id(env, rs, "技術安裝")))
    assert r.status_code == 400 and "完整管理權限" in r.json()["detail"]


def test_reseller_org_accepts_custom_full_manager_role(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    mgr = next(r for r in _roles(env, rs, "rmgr").json()["roles"] if r["name"] == "管理員")
    new = c.post(f"/orgs/{rs.id}/job-roles", json={"name": "副管理員", "copy_from_id": mgr["id"]},
                 headers=h(env["rmgr"]))
    assert new.status_code == 201
    r = c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]), json=_member_body("rs_deputy", new.json()["id"]))
    assert r.status_code == 201, r.text


def test_end_user_org_viewer_ok(env):
    c, h, eu = env["c"], env["hdr"], env["eu"]
    r = c.post(f"/orgs/{eu.id}/members", headers=h(env["emgr"]),
               json=_member_body("eu_view", _role_id(env, eu, "唯讀", "emgr")))
    assert r.status_code == 201, r.text


def test_invite_with_restricted_role_rejected(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    r = c.post(f"/orgs/{rs.id}/invites", json={"job_role_id": _role_id(env, rs, "業務")}, headers=h(env["rmgr"]))
    assert r.status_code == 400 and "完整管理權限" in r.json()["detail"]


def test_narrow_manager_role_with_members_rejected(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    mgr = next(r for r in _roles(env, rs, "rmgr").json()["roles"] if r["name"] == "管理員")
    new = c.post(f"/orgs/{rs.id}/job-roles", json={"name": "副管理員", "copy_from_id": mgr["id"]},
                 headers=h(env["rmgr"])).json()
    assert c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]),
                  json=_member_body("rs_deputy2", new["id"])).status_code == 201
    r = c.patch(f"/orgs/{rs.id}/job-roles/{new['id']}", json={"actions": ["view", "stream"]},
                headers=h(env["rmgr"]))
    assert r.status_code == 400 and "完整管理權限" in r.json()["detail"]


def test_narrow_manager_role_without_members_ok(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    mgr = next(r for r in _roles(env, rs, "rmgr").json()["roles"] if r["name"] == "管理員")
    new = c.post(f"/orgs/{rs.id}/job-roles", json={"name": "副管理員", "copy_from_id": mgr["id"]},
                 headers=h(env["rmgr"])).json()
    r = c.patch(f"/orgs/{rs.id}/job-roles/{new['id']}", json={"actions": ["view", "stream"]},
                headers=h(env["rmgr"]))
    assert r.status_code == 200


def test_delete_move_to_restricted_role_rejected(env):
    c, h, rs = env["c"], env["hdr"], env["rs"]
    mgr = next(r for r in _roles(env, rs, "rmgr").json()["roles"] if r["name"] == "管理員")
    new = c.post(f"/orgs/{rs.id}/job-roles", json={"name": "副管理員", "copy_from_id": mgr["id"]},
                 headers=h(env["rmgr"])).json()
    c.post(f"/orgs/{rs.id}/members", headers=h(env["rmgr"]), json=_member_body("rs_deputy3", new["id"]))
    r = c.delete(f"/orgs/{rs.id}/job-roles/{new['id']}?move_to={_role_id(env, rs, '業務')}", headers=h(env["rmgr"]))
    assert r.status_code == 400 and "完整管理權限" in r.json()["detail"]


def test_is_assignable_tier_role_matches_assert():
    from permissions.writes import create_org
    from tests.perm_helpers import make_factory
    S = make_factory()
    with S() as s:
        admin = create_org(s, "平台", "admin")
        reseller = create_org(s, "二房東", "reseller")
        eu = create_org(s, "客戶", "end_user")
        ra = org_roles.seed_org_roles(s, admin)
        rr = org_roles.seed_org_roles(s, reseller)
        re = org_roles.seed_org_roles(s, eu)
        s.commit()
        assert org_roles.is_assignable_tier_role(s, admin, ra["admin.sysadmin"]) is True
        assert org_roles.is_assignable_tier_role(s, admin, ra["admin.sales"]) is False
        assert org_roles.is_assignable_tier_role(s, reseller, rr["reseller.manager"]) is True
        assert org_roles.is_assignable_tier_role(s, reseller, rr["reseller.installer"]) is False
        assert org_roles.is_assignable_tier_role(s, eu, re["end_user.viewer"]) is True
