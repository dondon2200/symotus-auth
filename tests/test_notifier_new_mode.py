"""Task 8（S5）：new 模式開機通知收件人改以 can(view) 判斷；legacy 維持 notify.subscribe 政策。"""
import pytest

import permissions.settings as ps
from models import CameraAccess, UserLineAccount, Organization
from permissions.catalog import invalidate_role_actions_cache
from permissions.writes import (
    create_org, get_or_create_admin_org, set_member, set_ownership,
    add_reseller_customer, grant_camera,
)
from policies import invalidate_cache
from services.billing_v2 import invalidate_lock_cache
from services.camera_notifier import get_notify_line_ids
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def w(monkeypatch):
    factory = make_factory()
    s = factory()
    UserLineAccount.__table__.create(s.get_bind(), checkfirst=True)
    monkeypatch.setattr(ps, "session_factory", factory)
    invalidate_role_actions_cache(); invalidate_lock_cache(); invalidate_cache(); ps.invalidate()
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
    # 被分享列：granted_by 為他人、stream_only、已訂閱
    s.add(CameraAccess(camera_id=CAM, user_id=viewer.id, granted_by=99,
                       permission_level="stream_only", notify_on_online=True, invitation_id=0))
    s.commit()
    yield dict(s=s, eu=eu, viewer=viewer)
    s.close()
    invalidate_role_actions_cache(); invalidate_lock_cache(); invalidate_cache(); ps.invalidate()


def _mode(w, mode):
    ps.set_engine_mode(w["s"], mode)
    ps.invalidate()


def test_new_mode_stream_only_customer_is_notified(w):
    _mode(w, "new")
    assert get_notify_line_ids(CAM, w["s"]) == ["L-viewer"]


def test_new_mode_disabled_org_not_notified(w):
    _mode(w, "new")
    org = w["s"].get(Organization, w["eu"].id)
    org.status = "disabled"; w["s"].commit()
    assert get_notify_line_ids(CAM, w["s"]) == []


@pytest.mark.parametrize("mode", ["legacy", "shadow"])
def test_legacy_and_shadow_keep_notify_subscribe_filter(w, mode):
    """舊規則：stream_only 的被分享列不過 notify.subscribe，即使新規則會放行。"""
    _mode(w, mode)
    assert get_notify_line_ids(CAM, w["s"]) == []


# ── 2026-12-11：平台管理員不再預設收到所有相機的開機通知，要自己訂閱 ──
def _admin(w):
    s = w["s"]
    adm = add_user(s, 50, "symotus_admin")
    set_member(s, adm, get_or_create_admin_org(s), "admin.sysadmin")
    s.add(UserLineAccount(user_id=adm.id, line_user_id="L-admin")); s.commit()
    return adm


@pytest.mark.parametrize("mode", ["legacy", "shadow", "new"])
def test_admin_without_subscription_not_notified(w, mode):
    _mode(w, mode)
    _admin(w)
    assert "L-admin" not in get_notify_line_ids(CAM, w["s"])


@pytest.mark.parametrize("mode", ["legacy", "shadow", "new"])
def test_admin_with_subscription_notified(w, mode):
    _mode(w, mode)
    adm = _admin(w)
    w["s"].add(CameraAccess(camera_id=CAM, user_id=adm.id, granted_by=adm.id,
                            permission_level="stream_only", notify_on_online=True, invitation_id=0))
    w["s"].commit()
    assert "L-admin" in get_notify_line_ids(CAM, w["s"])


def test_admin_is_subscribed_needs_explicit_row(w):
    from routers.cameras import _is_subscribed
    adm = _admin(w)
    assert _is_subscribed(w["s"], CAM, adm) is False
