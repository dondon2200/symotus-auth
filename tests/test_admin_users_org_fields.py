"""GET /admin/users 帶組織與職務欄位（子專案 4B-1 帳號清單第二行用）。"""
from fastapi.testclient import TestClient

from tests.perm_helpers import make_factory, add_user, add_org_member


def _client(S, user):
    import main
    from auth import get_current_user
    from database import get_db

    def _db():
        with S() as s:
            yield s
    main.app.dependency_overrides[get_db] = _db
    main.app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(main.app)


def test_admin_users_has_org_and_job_role(monkeypatch):
    from permissions.writes import create_org
    import routers.admin as admin_router
    S = make_factory()
    with S() as s:
        plat = create_org(s, "Symotus", "admin")
        eu = create_org(s, "工地甲", "end_user")
        me = add_org_member(s, 1, plat, "admin.sysadmin")
        add_org_member(s, 2, eu, "end_user.viewer")
        add_user(s, 3, "end_user")  # 訪客：沒有組織
        s.commit()
        s.refresh(me)
        s.expunge(me)
    monkeypatch.setattr(admin_router, "_is_admin", lambda *_a, **_k: True)
    c = _client(S, me)
    try:
        rows = {r["id"]: r for r in c.get("/admin/users", headers={"Authorization": "Bearer x"}).json()}
    finally:
        import main
        main.app.dependency_overrides.clear()
    assert rows[1]["org_name"] == "Symotus" and rows[1]["org_tier"] == "admin"
    assert rows[1]["job_role_name"] == "系統管理員" and rows[1]["job_role_id"]
    assert rows[2]["org_tier"] == "end_user" and rows[2]["job_role_name"] == "唯讀"
    assert rows[3]["org_id"] is None and rows[3]["org_name"] is None and rows[3]["job_role_name"] is None
