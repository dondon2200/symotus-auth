"""ensure_org／grant_to_user／transfer_ownership：把帳號與相機接到組織制的共用寫入。"""
import pytest

from models import CameraGrant, GuestGrant, Organization, ResellerCustomer
from permissions.engine import can
from permissions.writes import InvariantError, active_grant, active_guest_grant, ensure_org, grant_to_user, transfer_ownership
from services.notify_prefs import is_enabled
from tests.perm_helpers import add_user, customer_camera, join_platform, make_factory, own_camera

CAM = 7


@pytest.fixture()
def s():
    s = make_factory()(); yield s; s.close()


def test_ensure_org_by_role(s):
    admin, res, guest = add_user(s, 1, "symotus_admin"), add_user(s, 2, "reseller"), add_user(s, 3)
    for u in (admin, res, guest):
        ensure_org(s, u)
    assert s.get(Organization, admin.org_id).tier == "admin"
    assert s.get(Organization, res.org_id).tier == "reseller"
    assert guest.org_id is None                          # 沒有上層的 end_user 是訪客


def test_ensure_org_links_customer_to_reseller_and_is_idempotent(s):
    res = add_user(s, 2, "reseller"); ensure_org(s, res)
    eu = add_user(s, 3, reseller_id=res.id)
    ensure_org(s, eu); org_id = eu.org_id
    ensure_org(s, eu)
    assert eu.org_id == org_id and s.query(Organization).count() == 2
    [link] = s.query(ResellerCustomer).all()
    assert (link.reseller_org_id, link.end_user_org_id) == (res.org_id, eu.org_id)


def test_grant_to_customer_goes_to_his_org(s):
    res = add_user(s, 2, "reseller"); own_camera(s, CAM, res)
    eu = add_user(s, 3, reseller_id=res.id); ensure_org(s, eu)
    assert grant_to_user(s, CAM, eu, "full", by=res) == "full"
    assert active_grant(s, CAM, eu.org_id).level == "full" and s.query(GuestGrant).count() == 0
    assert is_enabled(s, eu.id, CAM)


def test_grant_to_orgless_user_is_capped_guest(s):
    res = add_user(s, 2, "reseller"); own_camera(s, CAM, res)
    eu = add_user(s, 3)
    assert grant_to_user(s, CAM, eu, "full", by=res) == "photos_stream"
    assert active_guest_grant(s, CAM, eu.id).level == "photos_stream"
    assert not can(s, eu, "settings", CAM).allowed


def test_grant_to_other_reseller_refused_and_owner_is_noop(s):
    res, other = add_user(s, 2, "reseller"), add_user(s, 3, "reseller")
    own_camera(s, CAM, res); ensure_org(s, other)
    with pytest.raises(InvariantError):
        grant_to_user(s, CAM, other, "full", by=res)
    assert grant_to_user(s, CAM, res, "stream_only", by=res) == "full"
    assert s.query(CameraGrant).count() == 0


def test_transfer_revokes_old_resellers_grants_only(s):
    admin = add_user(s, 1, "symotus_admin"); join_platform(s, admin)
    a, b = add_user(s, 2, "reseller"), add_user(s, 3, "reseller")
    own_camera(s, CAM, a); ensure_org(s, b)
    c1, c2 = add_user(s, 4), add_user(s, 5)
    customer_camera(s, CAM, c1, "full", reseller=a)
    customer_camera(s, CAM, c2, "full")                  # 平台授權的
    assert transfer_ownership(s, CAM, b.org_id, by=admin.id) == 1
    assert not can(s, c1, "view", CAM).allowed and can(s, c2, "view", CAM).allowed
    assert can(s, b, "device", CAM).allowed and not can(s, a, "view", CAM).allowed
