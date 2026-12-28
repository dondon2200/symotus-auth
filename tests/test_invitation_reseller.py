"""分享邀請時 reseller 從屬回填的回歸測試。

背景（routers/invitations.py:194）：
- end_user 若無 reseller_id，接受 reseller/admin 的邀請後自動掛到該邀請者旗下
- 若已有 reseller_id，則不覆寫（保留現有從屬）
"""
import pytest

from permissions.writes import active_guest_grant, ensure_org
from routers.invitations import CreateInvitationBody, create_invitation, accept_invitation
from tests.perm_helpers import add_user, customer_camera, join_platform, make_factory, own_camera


@pytest.fixture()
def db():
    s = make_factory()()
    yield s
    s.close()


@pytest.fixture()
def reseller_r1(db):
    u = add_user(db, 1, "reseller"); ensure_org(db, u); db.commit()
    return u


@pytest.fixture()
def reseller_r2(db):
    u = add_user(db, 2, "reseller"); ensure_org(db, u); db.commit()
    return u


@pytest.fixture()
def end_user_with_reseller(db, reseller_r1):
    u = add_user(db, 10, reseller_id=reseller_r1.id); ensure_org(db, u); db.commit()
    return u


@pytest.fixture()
def end_user_without_reseller(db):
    return add_user(db, 20)


def _create_invitation(db, inviter, camera_id=7, level="photos_stream", invitee_email=None):
    """輔助函式：建立邀請"""
    kw = {}
    if level == "full":
        kw["invitee_email"] = invitee_email or "invitee@x.com"   # spec 2026-09-02 S2：full 必須指定對象
    body = CreateInvitationBody(
        camera_id=camera_id, camera_name=f"cam{camera_id}",
        permission_level=level, **kw
    )
    if inviter.role == "reseller":
        own_camera(db, camera_id, inviter)          # 發連結的人要負責這台相機
    return create_invitation(body, db=db, current_user=inviter)


def test_accept_invitation_does_not_overwrite_existing_reseller_id(
    db, reseller_r1, reseller_r2, end_user_with_reseller
):
    """
    已有 reseller_id=R1 的 end_user，接受 R2 發出的邀請後，
    reseller_id 應保持為 R1，不被 R2 覆寫。
    """
    # 驗證初始狀態
    db.refresh(end_user_with_reseller)
    assert end_user_with_reseller.reseller_id == reseller_r1.id

    # R2 建立邀請
    inv = _create_invitation(db, reseller_r2, camera_id=7, level="photos_stream")

    # end_user_with_reseller 接受 R2 的邀請
    accept_invitation(inv["token"], db=db, current_user=end_user_with_reseller)

    # 驗證：reseller_id 應保持為 R1，而非被改成 R2
    db.refresh(end_user_with_reseller)
    assert end_user_with_reseller.reseller_id == reseller_r1.id, \
        f"Expected reseller_id to remain {reseller_r1.id}, but got {end_user_with_reseller.reseller_id}"

    # 邀請確實被接受
    assert active_guest_grant(db, 7, end_user_with_reseller.id).level == "photos_stream"


def test_accept_invitation_fills_empty_reseller_id(
    db, reseller_r1, end_user_without_reseller
):
    """
    reseller_id=None 的 end_user，接受 reseller 的邀請後，
    reseller_id 應回填為邀請者（inviter）的 ID。
    """
    # 驗證初始狀態
    db.refresh(end_user_without_reseller)
    assert end_user_without_reseller.reseller_id is None

    # R1 建立邀請
    inv = _create_invitation(db, reseller_r1, camera_id=8, level="photos_stream")

    # end_user_without_reseller 接受邀請
    accept_invitation(inv["token"], db=db, current_user=end_user_without_reseller)

    # 驗證：reseller_id 應回填為 R1（邀請者）
    db.refresh(end_user_without_reseller)
    assert end_user_without_reseller.reseller_id == reseller_r1.id, \
        f"Expected reseller_id to be filled with {reseller_r1.id}, but got {end_user_without_reseller.reseller_id}"

    # 邀請確實被接受
    assert active_guest_grant(db, 8, end_user_without_reseller.id).level == "photos_stream"


def test_accept_invitation_respects_admin_inviter_for_reseller_fill(
    db, end_user_without_reseller
):
    """
    reseller_id=None 的 end_user 接受 symotus_admin 發出的邀請，
    reseller_id 也應回填為該 admin 的 ID（admin 也滿足 inviter.role 條件）。
    """
    admin = add_user(db, 30, "symotus_admin"); join_platform(db, admin)

    # 驗證初始狀態
    db.refresh(end_user_without_reseller)
    assert end_user_without_reseller.reseller_id is None

    # admin 建立邀請
    inv = _create_invitation(db, admin, camera_id=9, level="stream_only")

    # end_user_without_reseller 接受邀請
    accept_invitation(inv["token"], db=db, current_user=end_user_without_reseller)

    # 驗證：reseller_id 應回填為 admin ID
    db.refresh(end_user_without_reseller)
    assert end_user_without_reseller.reseller_id == admin.id, \
        f"Expected reseller_id to be filled with {admin.id}, but got {end_user_without_reseller.reseller_id}"

    # 邀請確實被接受
    assert active_guest_grant(db, 9, end_user_without_reseller.id).level == "stream_only"


def test_accept_invitation_no_fill_if_inviter_is_end_user(db, reseller_r1):
    """客戶組織再分享出去：接受的人不會因此掛到任何人旗下，也不會有自己的組織。"""
    own_camera(db, 10, reseller_r1)
    user_b = add_user(db, 41); customer_camera(db, 10, user_b, "full", reseller=reseller_r1)
    user_a = add_user(db, 40)
    inv = _create_invitation(db, user_b, camera_id=10, level="stream_only")
    accept_invitation(inv["token"], db=db, current_user=user_a)
    db.refresh(user_a)
    assert user_a.reseller_id is None and user_a.org_id is None
    assert active_guest_grant(db, 10, user_a.id).level == "stream_only"


