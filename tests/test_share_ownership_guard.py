"""子專案 1 緊急修補：分享與授權一律要先有這台相機的分享資格（spec 2026-12-02 §10 #1）。

漏洞：reseller 的角色政策 camera.share.own 會蓋過歸屬與分享等級檢查——可對任意 camera_id
發連結、自己接受，得到 granted_by==自己 的「擁有者」列，再經 F-3 admin token fallback 寫入／刪除。
同類缺口也在帳號邀請 camera_ids 與 /users/cameras/{id}/access。
"""
import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import ARRAY, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from models import (Base, User, CameraInvitation, CameraAccess, AuditLog, FeaturePolicy,
                    RolePolicy, InviteToken)
from policies import invalidate_cache
from role_policies import invalidate_role_cache
from share_guard import shareable_level
from routers.invitations import (
    CreateInvitationBody, InviteSignupBody, create_invitation, accept_invitation,
    signup_via_invitation,
)
from routers.invites import create_invite
from schemas import InviteCreate
from routers.users import grant_camera_access, list_camera_access, grant_access_to_managed_user
import routers.cameras as cameras_mod

CAM = 7


@compiles(ARRAY, "sqlite")
def _array_as_json_for_sqlite(element, compiler, **kw):  # pragma: no cover - DDL only
    """InviteToken.camera_ids 是 PostgreSQL ARRAY；sqlite 只為建表改寫成 JSON（同 test_invites_camera_email_removed）。"""
    return "JSON"


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        User.__table__, CameraInvitation.__table__, CameraAccess.__table__, AuditLog.__table__,
        FeaturePolicy.__table__, RolePolicy.__table__, InviteToken.__table__,
    ])
    invalidate_cache(); invalidate_role_cache()   # 表為空 → 兩套政策都走程式內預設
    s = sessionmaker(bind=engine)()
    yield s
    s.close()
    invalidate_cache(); invalidate_role_cache()


def _user(db, id, role, reseller_id=None):
    u = User(id=id, username=f"u{id}", email=f"u{id}@x.com", role=role, reseller_id=reseller_id)
    db.add(u); db.commit()
    return u


def _grant(db, user, granted_by, level, camera_id=CAM):
    db.add(CameraAccess(camera_id=camera_id, user_id=user.id, granted_by=granted_by,
                        permission_level=level, invitation_id=0))
    db.commit()


def _invite(db, user, level, camera_id=CAM, **kw):
    if level == "full" and "invitee_email" not in kw:
        kw["invitee_email"] = "someone@x.com"
    body = CreateInvitationBody(camera_id=camera_id, camera_name="cam", permission_level=level, **kw)
    return create_invitation(body, db=db, current_user=user)


class _Req:
    """signup_via_invitation 的 _rate_limit 只讀 client.host 與 headers。"""
    class client:  # noqa: N801
        host = "127.0.0.1"
    headers: dict = {}


# ── shareable_level ─────────────────────────────────────────────

def test_admin_can_share_anything_at_full(db):
    admin = _user(db, 1, "symotus_admin")
    assert shareable_level(db, admin, CAM) == "full"


def test_no_grant_means_cannot_share(db):
    reseller = _user(db, 1, "reseller")
    assert shareable_level(db, reseller, CAM) is None


def test_owner_reseller_shares_up_to_own_level(db):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    assert shareable_level(db, reseller, CAM) == "full"


def test_owner_end_user_blocked_by_role_policy(db):
    eu = _user(db, 1, "end_user")
    _grant(db, eu, eu.id, "full")
    assert shareable_level(db, eu, CAM) is None


def test_shared_reseller_below_full_cannot_share_despite_role(db):
    """角色政策 camera.share.own 不得蓋過被分享者的等級檢查（漏洞核心）。"""
    owner = _user(db, 1, "reseller")
    other = _user(db, 2, "reseller")
    _grant(db, other, owner.id, "stream_only")
    assert shareable_level(db, other, CAM) is None


def test_shared_full_can_share(db):
    owner = _user(db, 1, "reseller")
    eu = _user(db, 2, "end_user")
    _grant(db, eu, owner.id, "full")
    assert shareable_level(db, eu, CAM) == "full"


def test_inactive_user_cannot_share(db):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    reseller.is_active = False; db.commit()
    assert shareable_level(db, reseller, CAM) is None


def test_null_is_active_cannot_share(db):
    """is_active 為 NULL 一律視為停用（fail-closed），與 get_current_user 的 is_active == True 一致。"""
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    reseller.is_active = None; db.commit()
    assert shareable_level(db, reseller, CAM) is None


# ── POST /invitations ───────────────────────────────────────────

def test_reseller_cannot_invite_for_camera_without_grant(db):
    reseller = _user(db, 1, "reseller")
    with pytest.raises(HTTPException) as e:
        _invite(db, reseller, "stream_only", is_public=True)
    assert e.value.status_code == 403


def test_shared_reseller_with_low_level_cannot_invite(db):
    owner = _user(db, 1, "reseller")
    other = _user(db, 2, "reseller")
    _grant(db, other, owner.id, "stream_only")
    with pytest.raises(HTTPException) as e:
        _invite(db, other, "full")
    assert e.value.status_code == 403


def test_invitation_level_capped_by_own_level(db):
    """admin 把 camera.share 放寬到 photos_stream 時，持 photos_stream 者仍不能發 full 連結。"""
    db.add(FeaturePolicy(feature_key="camera.share", min_level="photos_stream", enabled=True))
    db.commit(); invalidate_cache()
    owner = _user(db, 1, "reseller")
    eu = _user(db, 2, "end_user")
    _grant(db, eu, owner.id, "photos_stream")
    assert _invite(db, eu, "photos_stream")["token"]
    with pytest.raises(HTTPException) as e:
        _invite(db, eu, "full")
    assert e.value.status_code == 403


def test_owner_reseller_can_still_invite(db):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    assert _invite(db, reseller, "full")["token"]


# ── 接受連結／用連結註冊 ────────────────────────────────────────

def test_cannot_accept_own_invitation(db):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    inv = _invite(db, reseller, "stream_only", is_public=True)
    with pytest.raises(HTTPException) as e:
        accept_invitation(inv["token"], db=db, current_user=reseller)
    assert e.value.status_code == 400
    acc = db.query(CameraAccess).filter_by(user_id=reseller.id, camera_id=CAM).one()
    assert acc.permission_level == "full" and acc.granted_by == reseller.id  # 原列不被改寫


def test_accept_fails_when_inviter_lost_access(db):
    """舊連結（修補前建立、或發連結者事後被撤銷）在接受時重新驗證發連結者的資格。"""
    reseller = _user(db, 1, "reseller")
    guest = _user(db, 2, "end_user")
    _grant(db, reseller, reseller.id, "full")
    inv = _invite(db, reseller, "photos_stream")
    db.query(CameraAccess).filter_by(user_id=reseller.id).delete(); db.commit()
    with pytest.raises(HTTPException) as e:
        accept_invitation(inv["token"], db=db, current_user=guest)
    assert e.value.status_code == 403
    assert db.query(CameraAccess).filter_by(user_id=guest.id).count() == 0


def test_accept_fails_when_link_level_exceeds_inviter_level(db):
    """修補前可建出「等級高於自己」的連結；接受時以發連結者目前等級為上限擋下。"""
    owner = _user(db, 1, "reseller")
    eu = _user(db, 2, "end_user")
    guest = _user(db, 3, "end_user")
    _grant(db, eu, owner.id, "full")
    inv = _invite(db, eu, "full", invitee_email=guest.email)
    db.query(CameraAccess).filter_by(user_id=eu.id).update({"permission_level": "photos_stream"})
    db.commit()
    with pytest.raises(HTTPException) as e:
        accept_invitation(inv["token"], db=db, current_user=guest)
    assert e.value.status_code == 403


def test_accept_still_works_normally(db):
    reseller = _user(db, 1, "reseller")
    guest = _user(db, 2, "end_user")
    _grant(db, reseller, reseller.id, "full")
    inv = _invite(db, reseller, "photos_stream")
    accept_invitation(inv["token"], db=db, current_user=guest)
    acc = db.query(CameraAccess).filter_by(user_id=guest.id, camera_id=CAM).one()
    assert acc.granted_by == reseller.id and acc.permission_level == "photos_stream"


def test_signup_fails_when_inviter_lost_access(db):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    inv = _invite(db, reseller, "photos_stream")
    db.query(CameraAccess).filter_by(user_id=reseller.id).delete(); db.commit()
    body = InviteSignupBody(email="new@x.com", username="newbie", password="Passw0rd!x")
    with pytest.raises(HTTPException) as e:
        asyncio.run(signup_via_invitation(inv["token"], body, request=_Req(), db=db))
    assert e.value.status_code == 403
    assert db.query(User).filter_by(email="new@x.com").count() == 0


# ── POST /invites（帳號邀請 camera_ids）──────────────────────────

def test_account_invite_rejects_cameras_without_share_right(db):
    reseller = _user(db, 1, "reseller")
    body = InviteCreate(email="x@y.com", camera_ids=[CAM], expires_hours=24)
    with pytest.raises(HTTPException) as e:
        create_invite(body, db=db, current_user=reseller)
    assert e.value.status_code == 403


def test_account_invite_allows_own_cameras(db, monkeypatch):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    # sqlite 綁不了 list 參數：閘門通過後的寫入改成空操作，只驗證沒被擋
    for name in ("add", "commit", "refresh"):
        monkeypatch.setattr(db, name, lambda *a, **k: None)
    body = InviteCreate(email="x@y.com", camera_ids=[CAM], expires_hours=24)
    assert create_invite(body, db=db, current_user=reseller)["camera_ids"] == [CAM]


# ── /users/cameras/{id}/access ──────────────────────────────────

def test_reseller_cannot_assign_foreign_camera_to_managed_user(db):
    reseller = _user(db, 1, "reseller")
    eu = _user(db, 2, "end_user", reseller_id=reseller.id)
    with pytest.raises(HTTPException) as e:
        grant_camera_access(CAM, {"user_id": eu.id}, db=db, current_user=reseller)
    assert e.value.status_code == 403
    assert db.query(CameraAccess).filter_by(user_id=eu.id).count() == 0


def test_reseller_assigns_own_camera_to_managed_user(db):
    reseller = _user(db, 1, "reseller")
    eu = _user(db, 2, "end_user", reseller_id=reseller.id)
    _grant(db, reseller, reseller.id, "full")
    grant_camera_access(CAM, {"user_id": eu.id}, db=db, current_user=reseller)
    assert db.query(CameraAccess).filter_by(user_id=eu.id, camera_id=CAM).count() == 1


def test_reseller_cannot_list_access_of_foreign_camera(db):
    reseller = _user(db, 1, "reseller")
    other = _user(db, 2, "reseller")
    _grant(db, other, other.id, "full")
    with pytest.raises(HTTPException) as e:
        list_camera_access(CAM, db=db, current_user=reseller)
    assert e.value.status_code == 404


# ── /users/camera-access ────────────────────────────────────────

def test_managed_grant_level_capped_and_policy_checked(db, monkeypatch):
    async def _no_token(user):
        return None
    monkeypatch.setattr(cameras_mod, "get_camera_backend_token", _no_token)
    db.add(FeaturePolicy(feature_key="camera.share", min_level="photos_stream", enabled=True))
    db.commit(); invalidate_cache()
    owner = _user(db, 1, "reseller")
    reseller = _user(db, 2, "reseller")
    eu = _user(db, 3, "end_user", reseller_id=reseller.id)
    _grant(db, reseller, owner.id, "photos_stream")
    with pytest.raises(HTTPException) as e:
        asyncio.run(grant_access_to_managed_user(
            body={"camera_id": CAM, "user_id": eu.id, "permission_level": "full"},
            db=db, current_user=reseller))
    assert e.value.status_code == 403
    out = asyncio.run(grant_access_to_managed_user(
        body={"camera_id": CAM, "user_id": eu.id, "permission_level": "photos_stream"},
        db=db, current_user=reseller))
    assert out["status"] == "created"


# ── 公開連結匿名觀看（public_camera._get_public_cam）──────────────

@pytest.fixture()
def public_env(monkeypatch):
    import routers.public_camera as pub
    async def _admin_tok(*a, **k):
        return "admin-token"
    monkeypatch.setattr(pub, "_get_admin_camera_token", _admin_tok)
    monkeypatch.setattr(pub, "locked_camera_ids", lambda db: set())
    return pub


def test_public_link_dies_when_inviter_lost_access(db, public_env):
    """修補前可對任意相機建公開連結，公開頁一律用 admin token 取圖 → 匿名可看任何相機。"""
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    inv = _invite(db, reseller, "stream_only", is_public=True)
    db.query(CameraAccess).filter_by(user_id=reseller.id).delete(); db.commit()
    with pytest.raises(HTTPException) as e:
        asyncio.run(public_env._get_public_cam(inv["token"], db))
    assert e.value.status_code == 404


def test_revoked_public_link_stops_working(db, public_env):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    inv = _invite(db, reseller, "stream_only", is_public=True)
    db.query(CameraInvitation).filter_by(token=inv["token"]).update({"status": "revoked"}); db.commit()
    with pytest.raises(HTTPException) as e:
        asyncio.run(public_env._get_public_cam(inv["token"], db))
    assert e.value.status_code == 404


def test_valid_public_link_still_works(db, public_env):
    reseller = _user(db, 1, "reseller")
    _grant(db, reseller, reseller.id, "full")
    inv = _invite(db, reseller, "stream_only", is_public=True)
    got, tok = asyncio.run(public_env._get_public_cam(inv["token"], db))
    assert got.camera_id == CAM and tok == "admin-token"
