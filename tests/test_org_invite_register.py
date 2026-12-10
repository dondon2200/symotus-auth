"""子專案 4A：用組織邀請連結註冊，直接成為該組織成員。"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import permissions.settings as ps
from database import get_db
from models import InviteToken, RefreshToken, User
from permissions import org_roles
from permissions.catalog import invalidate_role_actions_cache, seed_job_role_permissions
from permissions.writes import create_org
from routers.auth import router as auth_router
from tests.perm_helpers import add_org_member, make_factory


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    s = factory()
    RefreshToken.__table__.create(bind=s.get_bind(), checkfirst=True)
    monkeypatch.setattr(ps, "session_factory", factory)
    monkeypatch.setattr("routers.auth._rate_limit", lambda *a, **k: None)
    ps.invalidate(); invalidate_role_actions_cache(); org_roles.invalidate_cache()
    seed_job_role_permissions(s)
    rs = create_org(s, "Customervip", "reseller"); s.commit()
    mgr = add_org_member(s, 2, rs, "reseller.manager")
    app = FastAPI(); app.include_router(auth_router)
    app.dependency_overrides[get_db] = lambda: s
    with patch("routers.auth.get_camera_token", new=AsyncMock(return_value={})), TestClient(app) as c:
        yield dict(s=s, c=c, rs=rs, mgr=mgr)
    s.close(); ps.invalidate()


def _invite(s, org, mgr, role_key, **kw):
    role = org_roles.seed_org_roles(s, org)[role_key]
    inv = InviteToken(reseller_id=mgr.id, org_id=org.id, job_role_id=role.id, intended_role="end_user",
                      expires_at=datetime.utcnow() + timedelta(days=1), **kw)
    s.add(inv); s.commit()
    return inv, role


def test_register_with_org_invite_joins_org(env):
    inv, role = _invite(env["s"], env["rs"], env["mgr"], "reseller.manager")
    r = env["c"].post("/auth/register", json={"username": "newsales", "email": "ns@x.com",
                                              "password": "Kx7p2Qm9tR", "invite_token": inv.token})
    assert r.status_code == 200, r.text
    u = env["s"].query(User).filter_by(username="newsales").one()
    assert (u.org_id, u.job_role_id, u.role, u.reseller_id) == (env["rs"].id, role.id, "reseller", None)
    assert env["s"].get(InviteToken, inv.id).status == "accepted"


def test_register_with_org_invite_whose_role_was_deleted(env):
    inv, role = _invite(env["s"], env["rs"], env["mgr"], "reseller.manager")
    inv.job_role_id = 999999; env["s"].commit()
    r = env["c"].post("/auth/register", json={"username": "x1", "email": "x1@x.com",
                                              "password": "Kx7p2Qm9tR", "invite_token": inv.token})
    assert r.status_code == 400
    assert env["s"].query(User).filter_by(username="x1").first() is None


# ───────────── 最終審查修補（I3）：單次使用邀請要原子化 ─────────────

def _legacy_invite(s, mgr):
    inv = InviteToken(reseller_id=mgr.id, intended_role="end_user",
                      expires_at=datetime.utcnow() + timedelta(days=1))
    s.add(inv); s.commit()
    return inv


@pytest.mark.parametrize("kind", ["org", "legacy"])
def test_register_reusing_accepted_invite_is_rejected(env, kind):
    s = env["s"]
    inv = _invite(s, env["rs"], env["mgr"], "reseller.manager")[0] if kind == "org" else _legacy_invite(s, env["mgr"])
    r1 = env["c"].post("/auth/register", json={"username": "first1", "email": "f1@x.com",
                                               "password": "Kx7p2Qm9tR", "invite_token": inv.token})
    assert r1.status_code == 200, r1.text
    r2 = env["c"].post("/auth/register", json={"username": "second1", "email": "s1@x.com",
                                               "password": "Kx7p2Qm9tR", "invite_token": inv.token})
    assert r2.status_code == 400
    assert s.query(User).filter_by(username="second1").first() is None


@pytest.mark.parametrize("kind", ["org", "legacy"])
def test_register_race_invite_accepted_between_read_and_claim(env, monkeypatch, kind):
    """模擬併發：讀到 pending 之後、條件式更新之前，另一個請求先把邀請用掉 → 400，不建帳號。"""
    from sqlalchemy import text
    import routers.auth as auth_mod
    s = env["s"]
    inv = _invite(s, env["rs"], env["mgr"], "reseller.manager")[0] if kind == "org" else _legacy_invite(s, env["mgr"])
    inv_id = inv.id
    real_hash = auth_mod.hash_password

    def _hash_and_race(pw):
        # 另一個交易搶先接受同一張邀請並 commit
        s.execute(text("UPDATE invite_tokens SET status='accepted' WHERE id=:i"), {"i": inv_id})
        s.commit()
        return real_hash(pw)

    monkeypatch.setattr(auth_mod, "hash_password", _hash_and_race)
    r = env["c"].post("/auth/register", json={"username": "racer1", "email": "r1@x.com",
                                              "password": "Kx7p2Qm9tR", "invite_token": inv.token})
    assert r.status_code == 400, r.text
    assert "已被使用" in r.json()["detail"] or "過期" in r.json()["detail"]
    assert s.query(User).filter_by(username="racer1").first() is None
