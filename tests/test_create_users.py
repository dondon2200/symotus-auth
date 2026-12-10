"""Task 5：後台建帳 API。
POST /admin/users（symotus_admin 限定）與 POST /users（reseller 限定）。"""
import pytest
from fastapi import FastAPI

from routers.admin import router as admin_router
from routers.users import users_router
from auth import verify_password


@pytest.fixture()
def app():
    a = FastAPI()
    a.include_router(admin_router)
    a.include_router(users_router)
    return a


@pytest.fixture()
def admin(make_user):
    return make_user("plat_admin", "plat_admin@test.com", password="adminpass1", role="symotus_admin")


@pytest.fixture()
def reseller(make_user):
    return make_user("plat_reseller", "plat_reseller@test.com", password="resellerpass1", role="reseller")


@pytest.fixture()
def end_user(make_user):
    return make_user("plat_enduser", "plat_enduser@test.com", password="enduserpass1", role="end_user")


def test_admin建reseller成功(client, admin, auth_headers, db):
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": "new_reseller", "email": "new_reseller@test.com",
        "password": "secretpw1", "role": "reseller",
    })
    assert r.status_code == 201
    body = r.json()
    assert body["role"] == "reseller"
    assert body["username"] == "new_reseller"

    from models import User
    user = db.query(User).filter(User.username == "new_reseller").first()
    assert user.created_by == admin.id
    assert verify_password("secretpw1", user.hashed_password)

    # 密碼可用於登入（透過 auth router 驗證 hash 正確）
    from auth import verify_password as vp
    assert vp("secretpw1", user.hashed_password)


def test_reseller建end_user成功且歸屬正確(client, reseller, auth_headers, db):
    r = client.post("/users", headers=auth_headers(reseller), json={
        "username": "new_enduser", "email": "new_enduser@test.com",
        "password": "secretpw1",
    })
    assert r.status_code == 201
    body = r.json()
    assert body["role"] == "end_user"
    assert body["reseller_id"] == reseller.id

    from models import User
    user = db.query(User).filter(User.username == "new_enduser").first()
    assert user.reseller_id == reseller.id
    assert user.created_by == reseller.id


def test_reseller_body夾帶role與reseller_id仍被忽略(client, reseller, auth_headers, db):
    other = None
    r = client.post("/users", headers=auth_headers(reseller), json={
        "username": "sneaky", "email": "sneaky@test.com",
        "password": "secretpw1", "role": "symotus_admin", "reseller_id": 9999,
    })
    assert r.status_code == 201
    body = r.json()
    assert body["role"] == "end_user"
    assert body["reseller_id"] == reseller.id


def test_enduser呼叫admin_users回403(client, end_user, auth_headers):
    r = client.post("/admin/users", headers=auth_headers(end_user), json={
        "username": "x", "email": "x@test.com", "password": "secretpw1", "role": "end_user",
    })
    assert r.status_code == 403


def test_enduser呼叫users回403(client, end_user, auth_headers):
    r = client.post("/users", headers=auth_headers(end_user), json={
        "username": "y", "email": "y@test.com", "password": "secretpw1",
    })
    assert r.status_code == 403


def test_admin建帳username重複回409(client, admin, auth_headers, reseller):
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": reseller.username, "email": "unique@test.com",
        "password": "secretpw1", "role": "end_user",
    })
    assert r.status_code == 409


def test_admin建帳email重複回409(client, admin, auth_headers, reseller):
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": "unique_username", "email": reseller.email,
        "password": "secretpw1", "role": "end_user",
    })
    assert r.status_code == 409


def test_reseller建帳username重複回409(client, reseller, auth_headers, admin):
    r = client.post("/users", headers=auth_headers(reseller), json={
        "username": admin.username, "email": "unique2@test.com", "password": "secretpw1",
    })
    assert r.status_code == 409


def test_password過短回422_admin端點(client, admin, auth_headers):
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": "shortpw", "email": "shortpw@test.com",
        "password": "short1", "role": "end_user",
    })
    assert r.status_code == 422


def test_password過短回422_users端點(client, reseller, auth_headers):
    r = client.post("/users", headers=auth_headers(reseller), json={
        "username": "shortpw2", "email": "shortpw2@test.com", "password": "short1",
    })
    assert r.status_code == 422


def test_admin建帳role非法值回422(client, admin, auth_headers):
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": "badrole", "email": "badrole@test.com",
        "password": "secretpw1", "role": "superuser",
    })
    assert r.status_code == 422


def test_admin建帳夾帶camera_email被忽略(client, admin, auth_headers, db):
    """Task 5：後台建帳不再綁 Camera Backend 帳號。camera_email 已從
    AdminUserCreate 移除，body 夾帶時應被 Pydantic 靜默忽略（不 422），
    建出的 user.camera_email 一律為 None。"""
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": "no_camera_email", "email": "no_camera_email@test.com",
        "password": "secretpw1", "role": "end_user",
        "camera_email": "hacker@evil.com",
    })
    assert r.status_code == 201
    assert "camera_email" not in r.json()

    from models import User
    user = db.query(User).filter(User.username == "no_camera_email").first()
    assert user.camera_email is None


def test_admin_PUT夾帶camera_email與camera_user_id不生效(client, admin, reseller, auth_headers, db):
    """Task 5：PUT /admin/users/{id} 移除 camera_email/camera_user_id 可寫欄位，
    夾帶時原值不應被改動。"""
    from models import User
    target = db.query(User).filter(User.id == reseller.id).first()
    target.camera_email = "existing@symotus.com"
    target.camera_user_id = 7
    db.commit()

    r = client.put(f"/admin/users/{reseller.id}", headers=auth_headers(admin), json={
        "camera_email": "hacker@evil.com",
        "camera_user_id": 999,
        "is_active": True,
    })
    assert r.status_code == 200
    assert "camera_email" not in r.json()
    assert "camera_user_id" not in r.json()

    db.refresh(target)
    assert target.camera_email == "existing@symotus.com"
    assert target.camera_user_id == 7


def test_admin清單輸出不含camera_email(client, admin, reseller, auth_headers, db):
    """GET /admin/resellers 與 GET /admin/users 輸出移除 camera_email。"""
    from models import User
    target = db.query(User).filter(User.id == reseller.id).first()
    target.camera_email = "existing@symotus.com"
    db.commit()

    r1 = client.get("/admin/resellers", headers=auth_headers(admin))
    assert r1.status_code == 200
    assert all("camera_email" not in row for row in r1.json())

    r2 = client.get("/admin/users", headers=auth_headers(admin))
    assert r2.status_code == 200
    assert all("camera_email" not in row for row in r2.json())


# ── 所屬 Reseller 只給 end_user ───────────────────────────────────────────

@pytest.mark.parametrize("role", ["reseller", "symotus_admin"])
def test_admin建非end_user帶reseller_id回422(client, admin, reseller, auth_headers, db, role):
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": f"bad_{role}", "email": f"bad_{role}@test.com",
        "password": "secretpw1", "role": role, "reseller_id": reseller.id,
    })
    assert r.status_code == 422
    from models import User
    assert db.query(User).filter(User.username == f"bad_{role}").first() is None


def test_admin建end_user帶reseller_id成功(client, admin, reseller, auth_headers):
    r = client.post("/admin/users", headers=auth_headers(admin), json={
        "username": "eu_under_rs", "email": "eu_under_rs@test.com",
        "password": "secretpw1", "role": "end_user", "reseller_id": reseller.id,
    })
    assert r.status_code == 201
    assert r.json()["reseller_id"] == reseller.id


def test_PUT非end_user指定reseller_id回400(client, admin, reseller, make_user, auth_headers, db):
    other = make_user("rs2", "rs2@test.com", role="reseller")
    r = client.put(f"/admin/users/{other.id}", headers=auth_headers(admin), json={"reseller_id": reseller.id})
    assert r.status_code == 400
    db.refresh(other)
    assert other.reseller_id is None


def test_PUT同時改成reseller又帶reseller_id回400(client, admin, reseller, end_user, auth_headers, db):
    r = client.put(f"/admin/users/{end_user.id}", headers=auth_headers(admin),
                   json={"role": "reseller", "reseller_id": reseller.id})
    assert r.status_code == 400
    db.refresh(end_user)
    assert end_user.role == "end_user"


def test_PUT把end_user改成reseller自動解除從屬(client, admin, reseller, end_user, auth_headers, db):
    end_user.reseller_id = reseller.id
    db.commit()
    r = client.put(f"/admin/users/{end_user.id}", headers=auth_headers(admin), json={"role": "reseller"})
    assert r.status_code == 200
    assert r.json()["role"] == "reseller"
    assert r.json()["reseller_id"] is None


def test_PUT解除非end_user的從屬仍可用(client, admin, reseller, auth_headers):
    r = client.put(f"/admin/users/{reseller.id}", headers=auth_headers(admin), json={"reseller_id": None})
    assert r.status_code == 200


def test_PUT_end_user指定reseller_id成功(client, admin, reseller, end_user, auth_headers):
    r = client.put(f"/admin/users/{end_user.id}", headers=auth_headers(admin), json={"reseller_id": reseller.id})
    assert r.status_code == 200
    assert r.json()["reseller_id"] == reseller.id
