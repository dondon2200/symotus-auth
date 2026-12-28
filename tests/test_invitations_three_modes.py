"""三模式邀請邏輯（spec D1/D2＋定案②）。"""
import pytest
from fastapi import HTTPException

from models import GuestGrant
from permissions.engine import camera_relation
from permissions.writes import active_guest_grant
from routers.invitations import (
    CreateInvitationBody, create_invitation, accept_invitation, cancel_invitation,
)
from tests.perm_helpers import add_user, customer_camera, make_factory, own_camera


@pytest.fixture()
def db():
    s = make_factory()()
    yield s
    s.close()


@pytest.fixture()
def owner(db):
    u = add_user(db, 1, "reseller"); own_camera(db, 7, u)
    return u


@pytest.fixture()
def guest(db):
    return add_user(db, 2)


def _active(db):
    db.expire_all()
    return sorted(g.user_id for g in db.query(GuestGrant).filter(GuestGrant.revoked_at.is_(None)))


def _create(db, owner, level, is_public=False, **kw):
    if level == "full" and "invitee_email" not in kw:
        kw["invitee_email"] = "invitee@x.com"   # spec 2026-09-02 S2：full 必須指定對象
    body = CreateInvitationBody(camera_id=7, camera_name="cam7",
                                permission_level=level, is_public=is_public, **kw)
    return create_invitation(body, db=db, current_user=owner)


def test_one_link_per_mode(db, owner):
    """D1：同相機不同模式各自成鏈，同模式重複建立回收舊連結。"""
    a = _create(db, owner, "full")
    b = _create(db, owner, "stream_only")
    assert a["token"] != b["token"]
    again = _create(db, owner, "full")
    assert again["token"] == a["token"] and again.get("reused") is True


def test_public_only_for_stream_only(db, owner):
    with pytest.raises(HTTPException) as e:
        _create(db, owner, "full", is_public=True)
    assert e.value.status_code == 400


def test_unknown_level_rejected(db, owner):
    with pytest.raises(HTTPException) as e:
        _create(db, owner, "root")
    assert e.value.status_code == 400


def test_accept_stamps_invitation_id(db, owner, guest):
    inv = _create(db, owner, "photos_stream")
    accept_invitation(inv["token"], db=db, current_user=guest)
    acc = active_guest_grant(db, 7, guest.id)
    assert acc.level == "photos_stream"
    assert acc.invitation_id == inv["id"]


def test_accept_latest_wins_up_and_down(db, owner, guest):
    """定案②：重複接受以最新為準（可升可降）。連結給的權限最高到「縮時與下載」。"""
    full_inv = _create(db, owner, "full", invitee_email=guest.email)
    preview_inv = _create(db, owner, "stream_only")
    for inv, level in ((full_inv, "photos_stream"), (preview_inv, "stream_only"), (full_inv, "photos_stream")):
        accept_invitation(inv["token"], db=db, current_user=guest)
        g = active_guest_grant(db, 7, guest.id)
        assert (g.level, g.invitation_id) == (level, inv["id"])


def test_revoke_only_kills_own_grants(db, owner, guest):
    """D2：撤「僅預覽」連結不影響同相機其他連結給出的授權。"""
    full_inv = _create(db, owner, "full", invitee_email=guest.email)
    preview_inv = _create(db, owner, "stream_only")
    other = add_user(db, 3)
    accept_invitation(full_inv["token"], db=db, current_user=guest)
    accept_invitation(preview_inv["token"], db=db, current_user=other)
    cancel_invitation(preview_inv["id"], db=db, current_user=owner)
    assert _active(db) == [guest.id]
    assert camera_relation(db, owner, 7) == ("owner_reseller", "full")


def test_platform_and_owner_accepting_a_link_get_no_guest_row(db, owner):
    """本來就有完整權限的人點了連結，不會被降成訪客，撤銷連結也不影響他。"""
    eu = add_user(db, 5); customer_camera(db, 7, eu, "full", reseller=owner)
    inv = _create(db, eu, "stream_only")
    accept_invitation(inv["token"], db=db, current_user=owner)
    assert _active(db) == []
    cancel_invitation(inv["id"], db=db, current_user=eu)
    assert camera_relation(db, owner, 7) == ("owner_reseller", "full")


# ── D4：full 被分享者可再分享（I7）─────────────────────────────────
def test_customer_can_reshare(db, owner, guest):
    customer_camera(db, 7, guest, "photos_stream", reseller=owner)
    assert _create(db, guest, "stream_only")["token"]


def test_link_guest_cannot_reshare(db, owner, guest):
    accept_invitation(_create(db, owner, "photos_stream")["token"], db=db, current_user=guest)
    with pytest.raises(HTTPException) as e:
        _create(db, guest, "stream_only")
    assert e.value.status_code == 403


def test_no_grant_cannot_reshare(db, owner, guest):
    with pytest.raises(HTTPException) as e:
        _create(db, guest, "stream_only")
    assert e.value.status_code == 404                    # 看不到的相機，不透露它存在


def test_end_user_can_cancel_own_link_but_not_others(db, owner, guest):
    """再分享的客戶可撤自己發的連結（連帶收回授權）；其他人撤不到。"""
    customer_camera(db, 7, guest, "full", reseller=owner)
    inv = _create(db, guest, "stream_only")
    other, stranger = add_user(db, 3), add_user(db, 4)
    accept_invitation(inv["token"], db=db, current_user=other)
    with pytest.raises(HTTPException) as e:
        cancel_invitation(inv["id"], db=db, current_user=stranger)
    assert e.value.status_code == 404
    cancel_invitation(inv["id"], db=db, current_user=guest)
    assert _active(db) == [] and camera_relation(db, guest, 7) == ("customer", "full")


