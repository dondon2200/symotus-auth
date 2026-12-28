"""分享與授權一律要先有這台相機的分享資格，而且不能分享高於自己的等級。

2026-12-02 補的漏洞：曾經可以對任意 camera_id 發連結、自己接受，就變成那台相機的「擁有者」。"""
import asyncio

import pytest
from fastapi import HTTPException
from models import CameraInvitation, GuestGrant, User
from permissions.engine import camera_relation
from permissions.writes import active_guest_grant, transfer_ownership
from routers.invitations import (
    CreateInvitationBody, InviteSignupBody, create_invitation, accept_invitation,
    signup_via_invitation,
)
from routers.invites import create_invite
from schemas import InviteCreate
from share_guard import shareable_level
from tests.perm_helpers import add_user, customer_camera, guest_camera, join_platform, make_factory, own_camera

CAM = 7


@pytest.fixture()
def db():
    s = make_factory()()
    yield s
    s.close()


def _user(db, id, role, **kw):
    u = add_user(db, id, role, **kw)
    if role == "symotus_admin":
        join_platform(db, u)
    return u


def _lose(db):
    """相機被平台收回：原本負責的二房東不再有任何權限。"""
    transfer_ownership(db, CAM, None, by=None); db.commit()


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
    own_camera(db, CAM, reseller)
    assert shareable_level(db, reseller, CAM) == "full"


def test_guest_cannot_reshare(db):
    """訪客拿到「縮時與下載」也不能再分享出去。"""
    guest = _user(db, 1, "end_user"); guest_camera(db, CAM, guest, "photos_stream")
    assert shareable_level(db, guest, CAM) is None


def test_reseller_as_guest_cannot_share(db):
    """二房東身分不會蓋過關係：他只是這台相機的訪客，就不能分享（漏洞核心）。"""
    other = _user(db, 2, "reseller"); guest_camera(db, CAM, other, "stream_only")
    assert shareable_level(db, other, CAM) is None


def test_customer_shares_up_to_org_level(db):
    owner = _user(db, 1, "reseller"); own_camera(db, CAM, owner)
    eu = _user(db, 2, "end_user"); customer_camera(db, CAM, eu, "photos_stream", reseller=owner)
    assert shareable_level(db, eu, CAM) == "photos_stream"
    customer_camera(db, CAM, eu, "stream_only", reseller=owner)
    assert shareable_level(db, eu, CAM) is None                 # 只能看的等級不含分享


def test_inactive_user_cannot_share(db):
    reseller = _user(db, 1, "reseller")
    own_camera(db, CAM, reseller)
    reseller.is_active = False; db.commit()
    assert shareable_level(db, reseller, CAM) is None


def test_null_is_active_cannot_share(db):
    """is_active 為 NULL 一律視為停用（fail-closed），與 get_current_user 的 is_active == True 一致。"""
    reseller = _user(db, 1, "reseller")
    own_camera(db, CAM, reseller)
    reseller.is_active = None; db.commit()
    assert shareable_level(db, reseller, CAM) is None


# ── POST /invitations ───────────────────────────────────────────

def test_reseller_cannot_invite_for_camera_without_grant(db):
    reseller = _user(db, 1, "reseller")
    with pytest.raises(HTTPException) as e:
        _invite(db, reseller, "stream_only", is_public=True)
    assert e.value.status_code == 404


def test_invitation_level_capped_by_own_level(db):
    owner = _user(db, 1, "reseller"); own_camera(db, CAM, owner)
    eu = _user(db, 2, "end_user"); customer_camera(db, CAM, eu, "photos_stream", reseller=owner)
    assert _invite(db, eu, "photos_stream")["token"]
    with pytest.raises(HTTPException) as e:
        _invite(db, eu, "full")
    assert e.value.status_code == 403


def test_owner_reseller_can_still_invite(db):
    reseller = _user(db, 1, "reseller")
    own_camera(db, CAM, reseller)
    assert _invite(db, reseller, "full")["token"]


# ── 接受連結／用連結註冊 ────────────────────────────────────────

def test_cannot_accept_own_invitation(db):
    reseller = _user(db, 1, "reseller")
    own_camera(db, CAM, reseller)
    inv = _invite(db, reseller, "stream_only", is_public=True)
    with pytest.raises(HTTPException) as e:
        accept_invitation(inv["token"], db=db, current_user=reseller)
    assert e.value.status_code == 400
    assert camera_relation(db, reseller, CAM) == ("owner_reseller", "full")
    assert db.query(GuestGrant).count() == 0


def test_accept_fails_when_inviter_lost_access(db):
    """舊連結（修補前建立、或發連結者事後被撤銷）在接受時重新驗證發連結者的資格。"""
    reseller = _user(db, 1, "reseller")
    guest = _user(db, 2, "end_user")
    own_camera(db, CAM, reseller)
    inv = _invite(db, reseller, "photos_stream")
    _lose(db)
    with pytest.raises(HTTPException) as e:
        accept_invitation(inv["token"], db=db, current_user=guest)
    assert e.value.status_code == 403
    assert db.query(GuestGrant).count() == 0


def test_accept_fails_when_link_level_exceeds_inviter_level(db):
    """發連結的人事後被調降等級：接受時以他目前的等級為上限擋下。"""
    owner = _user(db, 1, "reseller"); own_camera(db, CAM, owner)
    eu = _user(db, 2, "end_user"); customer_camera(db, CAM, eu, "full", reseller=owner)
    guest = _user(db, 3, "end_user")
    inv = _invite(db, eu, "full", invitee_email=guest.email)
    customer_camera(db, CAM, eu, "photos_stream", reseller=owner)
    with pytest.raises(HTTPException) as e:
        accept_invitation(inv["token"], db=db, current_user=guest)
    assert e.value.status_code == 403


def test_accept_still_works_normally(db):
    reseller = _user(db, 1, "reseller")
    guest = _user(db, 2, "end_user")
    own_camera(db, CAM, reseller)
    inv = _invite(db, reseller, "photos_stream")
    accept_invitation(inv["token"], db=db, current_user=guest)
    g = active_guest_grant(db, CAM, guest.id)
    assert g.level == "photos_stream" and g.invitation_id == db.query(CameraInvitation).one().id


def test_signup_fails_when_inviter_lost_access(db):
    reseller = _user(db, 1, "reseller")
    own_camera(db, CAM, reseller)
    inv = _invite(db, reseller, "photos_stream")
    _lose(db)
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
    own_camera(db, CAM, reseller)
    # sqlite 綁不了 list 參數：閘門通過後的寫入改成空操作，只驗證沒被擋
    for name in ("add", "commit", "refresh"):
        monkeypatch.setattr(db, name, lambda *a, **k: None)
    body = InviteCreate(email="x@y.com", camera_ids=[CAM], expires_hours=24)
    assert create_invite(body, db=db, current_user=reseller)["camera_ids"] == [CAM]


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
    own_camera(db, CAM, reseller)
    inv = _invite(db, reseller, "stream_only", is_public=True)
    _lose(db)
    with pytest.raises(HTTPException) as e:
        asyncio.run(public_env._get_public_cam(inv["token"], db))
    assert e.value.status_code == 404


def test_revoked_public_link_stops_working(db, public_env):
    reseller = _user(db, 1, "reseller")
    own_camera(db, CAM, reseller)
    inv = _invite(db, reseller, "stream_only", is_public=True)
    db.query(CameraInvitation).filter_by(token=inv["token"]).update({"status": "revoked"}); db.commit()
    with pytest.raises(HTTPException) as e:
        asyncio.run(public_env._get_public_cam(inv["token"], db))
    assert e.value.status_code == 404


def test_valid_public_link_still_works(db, public_env):
    reseller = _user(db, 1, "reseller")
    own_camera(db, CAM, reseller)
    inv = _invite(db, reseller, "stream_only", is_public=True)
    got, tok = asyncio.run(public_env._get_public_cam(inv["token"], db))
    assert got.camera_id == CAM and tok == "admin-token"
