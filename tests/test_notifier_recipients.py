"""開機通知收件人：開著通知開關、而且現在還看得到這台相機的人。"""
import pytest

from models import UserLineAccount, Organization
from permissions.catalog import invalidate_role_actions_cache
from permissions.writes import (
    create_org, get_or_create_admin_org, set_member, set_ownership,
    add_reseller_customer, grant_camera,
)
from policies import invalidate_cache
from services.billing_v2 import invalidate_lock_cache
from services.camera_notifier import get_notify_line_ids
from services.notify_prefs import set_pref
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def w(monkeypatch):
    factory = make_factory()
    s = factory()
    UserLineAccount.__table__.create(s.get_bind(), checkfirst=True)
    invalidate_role_actions_cache(); invalidate_lock_cache(); invalidate_cache()
    get_or_create_admin_org(s)
    r1 = create_org(s, "甲代理", "reseller")
    eu = create_org(s, "營造廠", "end_user")
    set_ownership(s, CAM, r1.id)
    add_reseller_customer(s, r1.id, eu.id)
    grant_camera(s, CAM, eu.id, r1.id, "stream_only")
    s.commit()

    viewer = add_user(s, 1)
    set_member(s, viewer, eu, "end_user.viewer"); s.commit()
    s.add(UserLineAccount(user_id=viewer.id, line_user_id="L-viewer"))
    set_pref(s, viewer.id, CAM, True)
    s.commit()
    yield dict(s=s, eu=eu, viewer=viewer)
    s.close()
    invalidate_role_actions_cache(); invalidate_lock_cache(); invalidate_cache()


def test_stream_only_customer_is_notified(w):
    assert get_notify_line_ids(CAM, w["s"]) == ["L-viewer"]


def test_disabled_org_not_notified(w):
    org = w["s"].get(Organization, w["eu"].id)
    org.status = "disabled"; w["s"].commit()
    assert get_notify_line_ids(CAM, w["s"]) == []


# ── 2026-12-11：平台管理員不再預設收到所有相機的開機通知，要自己訂閱 ──
def _admin(w):
    s = w["s"]
    adm = add_user(s, 50, "symotus_admin")
    set_member(s, adm, get_or_create_admin_org(s), "admin.sysadmin")
    s.add(UserLineAccount(user_id=adm.id, line_user_id="L-admin")); s.commit()
    return adm


def test_admin_without_subscription_not_notified(w):
    _admin(w)
    assert "L-admin" not in get_notify_line_ids(CAM, w["s"])


def test_admin_with_subscription_notified(w):
    adm = _admin(w)
    set_pref(w["s"], adm.id, CAM, True)
    w["s"].commit()
    assert "L-admin" in get_notify_line_ids(CAM, w["s"])


def test_no_pref_row_means_off(w):
    from services.notify_prefs import default_on, is_enabled
    s, adm = w["s"], _admin(w)
    assert is_enabled(s, adm.id, CAM) is False
    default_on(s, adm.id, CAM)
    assert is_enabled(s, adm.id, CAM) is True
    set_pref(s, adm.id, CAM, False)
    default_on(s, adm.id, CAM)                    # 自己關過的，再取得一次相機也不會被打開
    assert is_enabled(s, adm.id, CAM) is False


def test_owner_reseller_member_is_notified(w):
    """二房東成員靠組織歸屬看得到相機，開了通知就要收得到（以前只看 camera_access，收不到）。"""
    s = w["s"]
    r1 = s.query(Organization).filter(Organization.name == "甲代理").one()
    m = add_user(s, 3, "reseller"); set_member(s, m, r1, "reseller.manager")
    s.add(UserLineAccount(user_id=m.id, line_user_id="L-res")); set_pref(s, m.id, CAM, True); s.commit()
    assert "L-res" in get_notify_line_ids(CAM, s)


def test_revoked_customer_not_notified_even_if_pref_on(w):
    from permissions.writes import active_grant, revoke_grant
    s = w["s"]
    revoke_grant(s, active_grant(s, CAM, w["eu"].id), "test"); s.commit()
    assert get_notify_line_ids(CAM, s) == []
