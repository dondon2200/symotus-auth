"""can(user, action, camera_id)（規格 §4.1、§4.2）。"""
import pytest

from models import Organization
from permissions.catalog import CAMERA_ACTIONS, invalidate_role_actions_cache
from permissions.engine import can, visible_camera_ids
from permissions.writes import (
    create_org, get_or_create_admin_org, set_member, set_ownership, add_reseller_customer,
    grant_camera, grant_guest, revoke_grant,
)
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def s():
    invalidate_role_actions_cache(); invalidate_lock_cache()
    session = make_factory()()
    yield session
    session.close()
    invalidate_role_actions_cache(); invalidate_lock_cache()


@pytest.fixture()
def w(s):
    """世界：admin 組織、甲代理（負責 CAM）、營造廠（甲授權 CAM，等級由測試決定）。"""
    admin = get_or_create_admin_org(s)
    r1 = create_org(s, "甲代理", "reseller")
    r2 = create_org(s, "乙代理", "reseller")
    eu = create_org(s, "營造廠", "end_user")
    set_ownership(s, CAM, r1.id)
    add_reseller_customer(s, r1.id, eu.id)
    s.commit()

    def person(id, org, job_role):
        u = add_user(s, id, {"admin": "symotus_admin", "reseller": "reseller", "end_user": "end_user"}[org.tier])
        set_member(s, u, org, job_role)
        s.commit()
        return u
    return dict(s=s, admin=admin, r1=r1, r2=r2, eu=eu, person=person)


def _allowed(s, u, cam=CAM):
    return {a for a in CAMERA_ACTIONS if can(s, u, a, cam).allowed}


def test_platform_follows_job_role_without_cap(w):
    sysadmin = w["person"](1, w["admin"], "admin.sysadmin")
    sales = w["person"](2, w["admin"], "admin.sales")
    assert _allowed(w["s"], sysadmin) == set(CAMERA_ACTIONS)
    assert _allowed(w["s"], sales) == {"view", "stream", "download", "timelapse", "link"}
    assert can(w["s"], sysadmin, "view", 999).relation == "platform"  # 任何相機


def test_owner_reseller_follows_job_role(w):
    mgr = w["person"](1, w["r1"], "reseller.manager")
    inst = w["person"](2, w["r1"], "reseller.installer")
    assert _allowed(w["s"], mgr) == set(CAMERA_ACTIONS) - {"engineering"}
    assert _allowed(w["s"], inst) == {"view", "stream", "settings", "control", "device"}
    assert can(w["s"], mgr, "view", CAM).relation == "owner_reseller"


def test_other_reseller_has_no_relation(w):
    other = w["person"](1, w["r2"], "reseller.manager")
    d = can(w["s"], other, "view", CAM)
    assert not d.allowed and d.reason == "no_relation"


@pytest.mark.parametrize("level,expected", [
    ("stream_only", {"view"}),
    ("photos_stream", {"view", "stream", "download", "timelapse", "link"}),
    ("full", {"view", "stream", "download", "timelapse", "link", "settings", "control"}),
])
def test_customer_manager_capped_by_level(w, level, expected):
    grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, level); w["s"].commit()
    mgr = w["person"](1, w["eu"], "end_user.manager")
    assert _allowed(w["s"], mgr) == expected


def test_customer_viewer_is_intersection(w):
    grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, "full"); w["s"].commit()
    viewer = w["person"](1, w["eu"], "end_user.viewer")
    assert _allowed(w["s"], viewer) == {"view", "stream"}


def test_revoked_grant_means_no_relation(w):
    g = grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, "full"); w["s"].commit()
    revoke_grant(w["s"], g, "test"); w["s"].commit()
    mgr = w["person"](1, w["eu"], "end_user.manager")
    assert can(w["s"], mgr, "view", CAM).reason == "no_relation"


def test_guest_only_view_stream_download(w):
    guest = add_user(w["s"], 9)
    grant_guest(w["s"], CAM, guest.id, "photos_stream"); w["s"].commit()
    assert _allowed(w["s"], guest) == {"view", "stream", "download"}
    assert can(w["s"], guest, "view", CAM).relation == "guest"


def test_customer_and_guest_take_union(w):
    grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, "stream_only"); w["s"].commit()
    viewer = w["person"](1, w["eu"], "end_user.viewer")
    grant_guest(w["s"], CAM, viewer.id, "photos_stream"); w["s"].commit()
    assert _allowed(w["s"], viewer) == {"view", "stream", "download"}


def test_customer_role_mismatch_still_allows_guest_path(w):
    # 客戶路徑因職務不符被跳過，不應擋掉同一人的訪客路徑
    grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, "full"); w["s"].commit()
    u = w["person"](1, w["eu"], "end_user.manager")
    u.job_role, u.job_role_id = "reseller.manager", None; w["s"].commit()  # 回填前的舊資料：只有字串
    grant_guest(w["s"], CAM, u.id, "photos_stream"); w["s"].commit()
    d = can(w["s"], u, "view", CAM)
    assert d.allowed and d.relation == "guest"
    assert can(w["s"], u, "settings", CAM).allowed is False


def test_customer_role_mismatch_without_guest_denied(w):
    grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, "full"); w["s"].commit()
    u = w["person"](1, w["eu"], "end_user.manager")
    u.job_role, u.job_role_id = "reseller.manager", None; w["s"].commit()  # 回填前的舊資料：只有字串
    assert can(w["s"], u, "view", CAM).reason == "job_role_mismatch"


# ── 硬規則：就算權限表被調寬也擋得住 ──────────────────────────

def _widen(s, job_role, action):
    from models import JobRolePermission
    s.query(JobRolePermission).filter_by(job_role=job_role, action=action).delete()
    s.add(JobRolePermission(tier=job_role.split(".")[0], job_role=job_role, action=action, allowed=True))
    s.commit(); invalidate_role_actions_cache()


def test_end_user_never_gets_device_even_if_widened(w):
    _widen(w["s"], "end_user.manager", "device")
    grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, "full"); w["s"].commit()
    mgr = w["person"](1, w["eu"], "end_user.manager")
    assert can(w["s"], mgr, "device", CAM).reason == "device_hard_rule"


def test_engineering_platform_only_even_if_widened(w):
    _widen(w["s"], "reseller.manager", "engineering")
    mgr = w["person"](1, w["r1"], "reseller.manager")
    assert can(w["s"], mgr, "engineering", CAM).reason == "engineering_platform_only"


# ── fail-closed ───────────────────────────────────────────────

def test_job_role_tier_mismatch_denied(w):
    u = w["person"](1, w["r1"], "reseller.manager")
    u.job_role, u.job_role_id = "end_user.manager", None; w["s"].commit()  # 回填前的舊資料：只有字串
    assert can(w["s"], u, "view", CAM).reason == "job_role_mismatch"


def test_disabled_org_denied(w):
    mgr = w["person"](1, w["r1"], "reseller.manager")
    w["r1"].status = "disabled"; w["s"].commit()
    assert can(w["s"], mgr, "view", CAM).reason == "org_disabled"


def test_missing_org_denied(w):
    u = add_user(w["s"], 1, "reseller", org_id=999, job_role="reseller.manager")
    assert can(w["s"], u, "view", CAM).reason == "org_missing"


def test_inactive_user_denied(w):
    mgr = w["person"](1, w["r1"], "reseller.manager")
    mgr.is_active = False; w["s"].commit()
    assert can(w["s"], mgr, "view", CAM).reason == "user_inactive"


def test_null_is_active_denied(w):
    mgr = w["person"](1, w["r1"], "reseller.manager")
    mgr.is_active = None; w["s"].commit()
    assert can(w["s"], mgr, "view", CAM).reason == "user_inactive"


def test_unknown_action_denied(w):
    mgr = w["person"](1, w["r1"], "reseller.manager")
    assert can(w["s"], mgr, "grant", CAM).reason.startswith("unknown_action")


def test_locked_camera_denied_except_platform(w, monkeypatch):
    import permissions.engine as eng
    monkeypatch.setattr(eng, "locked_camera_ids", lambda db: {CAM})
    mgr = w["person"](1, w["r1"], "reseller.manager")
    sysadmin = w["person"](2, w["admin"], "admin.sysadmin")
    assert can(w["s"], mgr, "view", CAM).reason == "camera_locked"
    assert can(w["s"], sysadmin, "view", CAM).allowed


# ── 可見相機 ─────────────────────────────────────────────────

def test_visible_camera_ids(w):
    set_ownership(w["s"], 8, w["r1"].id)
    grant_camera(w["s"], CAM, w["eu"].id, w["r1"].id, "stream_only")
    w["s"].commit()
    mgr = w["person"](1, w["r1"], "reseller.manager")
    eu_mgr = w["person"](2, w["eu"], "end_user.manager")
    sysadmin = w["person"](3, w["admin"], "admin.sysadmin")
    guest = add_user(w["s"], 4)
    grant_guest(w["s"], 9, guest.id, "stream_only"); w["s"].commit()
    assert visible_camera_ids(w["s"], mgr) == {CAM, 8}
    assert visible_camera_ids(w["s"], eu_mgr) == {CAM}
    assert visible_camera_ids(w["s"], sysadmin) is None
    assert visible_camera_ids(w["s"], guest) == {9}
