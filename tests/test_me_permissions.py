"""GET /me/permissions（子專案 3 Task 9，規格 §7）。"""
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import permissions.settings as ps
from auth import create_access_token
from database import get_db
from permissions.catalog import invalidate_role_actions_cache
from permissions.writes import create_org, get_or_create_admin_org, set_member, set_ownership
from routers.me_permissions import router
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user


@pytest.fixture()
def env():
    invalidate_role_actions_cache(); invalidate_lock_cache()
    s = make_factory()()
    ps.invalidate()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: s
    admin_org = get_or_create_admin_org(s)
    r1 = create_org(s, "甲代理", "reseller")
    s.commit()
    mgr = add_user(s, 2, "reseller")
    set_member(s, mgr, r1, "reseller.manager")
    loner = add_user(s, 3, "end_user")  # 沒有組織
    s.commit()
    hdr = lambda u: {"Authorization": f"Bearer {create_access_token(u, s)}"}
    with TestClient(app) as c:
        yield dict(s=s, c=c, r1=r1, mgr=mgr, loner=loner, hdr=hdr)
    s.close()
    ps.invalidate(); invalidate_role_actions_cache(); invalidate_lock_cache()


def test_no_camera_param_omits_cameras(env):
    r = env["c"].get("/me/permissions", headers=env["hdr"](env["mgr"]))
    assert r.status_code == 200
    b = r.json()
    assert "cameras" not in b
    assert b["org"] == {"id": env["r1"].id, "tier": "reseller", "job_role": "reseller.manager",
                        "job_role_id": env["mgr"].job_role_id, "job_role_name": "管理員"}
    assert b["engine_mode"] in ("legacy", "shadow", "new")
    assert "camera.create" in b["role_keys"]


def test_single_camera(env):
    set_ownership(env["s"], 7, env["r1"].id); env["s"].commit()
    b = env["c"].get("/me/permissions?camera_id=7", headers=env["hdr"](env["mgr"])).json()
    assert b["cameras"]["7"]["relation"] == "owner_reseller"
    assert "view" in b["cameras"]["7"]["actions"]


def test_multi_and_invisible_omitted(env):
    set_ownership(env["s"], 7, env["r1"].id); set_ownership(env["s"], 8, env["r1"].id); env["s"].commit()
    b = env["c"].get("/me/permissions?camera_ids=7,8,99", headers=env["hdr"](env["mgr"])).json()
    assert set(b["cameras"]) == {"7", "8"}


def test_too_many_422(env):
    ids = ",".join(str(i) for i in range(201))
    assert env["c"].get(f"/me/permissions?camera_ids={ids}", headers=env["hdr"](env["mgr"])).status_code == 422
    ids = ",".join(str(i) for i in range(200))
    assert env["c"].get(f"/me/permissions?camera_ids={ids}", headers=env["hdr"](env["mgr"])).status_code == 200


def test_non_integer_422(env):
    assert env["c"].get("/me/permissions?camera_ids=1,x", headers=env["hdr"](env["mgr"])).status_code == 422


def test_user_without_org(env):
    b = env["c"].get("/me/permissions?camera_id=7", headers=env["hdr"](env["loner"])).json()
    assert b["org"] is None and b["org_actions"] == [] and b["role_keys"] == [] and b["cameras"] == {}


def test_requires_login(env):
    assert env["c"].get("/me/permissions").status_code in (401, 403)


def test_200_cameras_time(env):
    for i in range(1, 201):
        set_ownership(env["s"], i, env["r1"].id)
    env["s"].commit()
    ids = ",".join(str(i) for i in range(1, 201))
    t = time.perf_counter()
    r = env["c"].get(f"/me/permissions?camera_ids={ids}", headers=env["hdr"](env["mgr"]))
    ms = (time.perf_counter() - t) * 1000
    print(f"MEASURED_MS={ms:.0f}")
    assert r.status_code == 200 and len(r.json()["cameras"]) == 200
    assert ms < 2000


def test_me_permissions_includes_roles_action(env):
    body = env["c"].get("/me/permissions", headers=env["hdr"](env["mgr"])).json()
    assert isinstance(body["org"]["job_role_id"], int)
    assert "roles" in body["org_actions"]
