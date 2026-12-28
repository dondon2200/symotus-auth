"""功能鍵有掛在該掛的路由上，而且依職務判斷（取出 Depends 直接呼叫）。"""
import inspect

import pytest
from fastapi import HTTPException

import routers.invitations as invitations_mod
import routers.invites as invites_mod
import routers.support as support_mod
import routers.users as users_mod
from models import CameraInvitation, InviteToken
from permissions.writes import create_org, set_member
from schemas import InviteCreate
from tests.perm_helpers import add_user, join_platform, make_factory


@pytest.fixture()
def w():
    s = make_factory()()
    org = create_org(s, "甲代理", "reseller")
    mgr = add_user(s, 1, "reseller"); set_member(s, mgr, org, "reseller.manager")
    sales = add_user(s, 2, "reseller"); set_member(s, sales, org, "reseller.installer")
    loner = add_user(s, 3)
    admin = add_user(s, 4, "symotus_admin"); join_platform(s, admin)
    s.commit()
    yield dict(s=s, mgr=mgr, installer=sales, loner=loner, admin=admin)
    s.close()


def _dep(fn):
    return inspect.signature(fn).parameters["current_user"].default.dependency


def _status(dep, user, db):
    try:
        dep(current_user=user, db=db)
    except HTTPException as e:
        return e.status_code
    return 200


@pytest.mark.parametrize("fn", [
    invites_mod.create_invite, invites_mod.list_invites, invites_mod.revoke_invite,
    users_mod.reseller_create_user, support_mod.create_grant, support_mod.revoke_grant])
def test_member_management_routes_follow_job_role(w, fn):
    dep, s = _dep(fn), w["s"]
    assert _status(dep, w["mgr"], s) == 200
    assert _status(dep, w["installer"], s) == 403     # 技術安裝沒有管理成員的權限
    assert _status(dep, w["loner"], s) == 403


@pytest.mark.parametrize("fn", [users_mod.reseller_create_user, support_mod.create_grant, support_mod.revoke_grant])
def test_reseller_only_routes_block_admin(w, fn):
    assert _status(_dep(fn), w["admin"], w["s"]) == 403


@pytest.mark.parametrize("fn", [invites_mod.create_invite, invites_mod.list_invites, invites_mod.revoke_invite])
def test_invite_routes_allow_admin(w, fn):
    assert _status(_dep(fn), w["admin"], w["s"]) == 200


def test_only_platform_can_invite_reseller(w):
    body = InviteCreate(email="x@y.com", intended_role="reseller", expires_hours=24)
    with pytest.raises(HTTPException) as e:
        invites_mod.create_invite(body, db=w["s"], current_user=w["mgr"])
    assert e.value.status_code == 403
    assert invites_mod.create_invite(body, db=w["s"], current_user=w["admin"])["intended_role"] == "reseller"


def test_revoke_account_invite_scoped_to_own(w):
    s = w["s"]
    out = invites_mod.create_invite(InviteCreate(email="x@y.com", expires_hours=24), db=s, current_user=w["admin"])
    with pytest.raises(HTTPException) as e:
        invites_mod.revoke_invite(out["token"], db=s, current_user=w["mgr"])
    assert e.value.status_code == 404
    mine = invites_mod.create_invite(InviteCreate(email="z@y.com", expires_hours=24), db=s, current_user=w["mgr"])
    invites_mod.revoke_invite(mine["token"], db=s, current_user=w["admin"])      # 平台可撤銷任何人的
    assert s.query(InviteToken).filter_by(token=mine["token"]).one().status == "revoked"


def test_cancel_camera_invitation_scoped_to_own(w):
    s = w["s"]
    s.add(CameraInvitation(camera_id=7, inviter_id=w["admin"].id, token="t", permission_level="stream_only")); s.commit()
    q = s.query(CameraInvitation)
    assert invitations_mod._scope_cancel(q, s, w["mgr"]).count() == 0
    assert invitations_mod._scope_cancel(q, s, w["admin"]).count() == 1
