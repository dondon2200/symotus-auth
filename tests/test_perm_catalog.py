"""目錄與職務權限（規格 §2.2、§2.3、§4.1 第 5 步）。"""
import pytest

from models import JobRolePermission
from permissions.catalog import (
    ALL_ACTIONS, JOB_ROLES, LEVEL_ACTIONS, GUEST_ACTIONS, cap_level,
    seed_job_role_permissions, role_actions, invalidate_role_actions_cache,
)
from tests.perm_helpers import make_factory


@pytest.fixture()
def s():
    invalidate_role_actions_cache()
    session = make_factory()()
    yield session
    session.close()
    invalidate_role_actions_cache()


# 規格 §2.3 的表，逐格照抄；改目錄時這裡一定要跟著改，避免悄悄放寬
SPEC_TABLE = {
    "admin.sysadmin":     "view stream download timelapse settings control device link grant members roles billing engineering",
    "admin.sales":        "view stream download timelapse link grant billing",
    "admin.maintenance":  "view stream download timelapse settings control device engineering",
    "admin.developer":    "view stream download timelapse settings control device engineering",
    "reseller.manager":   "view stream download timelapse settings control device link grant members roles billing",
    "reseller.sales":     "view stream download timelapse link grant billing",
    "reseller.installer": "view stream settings control device",
    "end_user.manager":   "view stream download timelapse settings control link members roles billing",
    "end_user.viewer":    "view stream",
}


@pytest.mark.parametrize("job_role,expected", SPEC_TABLE.items())
def test_defaults_match_spec_table(s, job_role, expected):
    assert role_actions(s, job_role) == frozenset(expected.split())


def test_catalog_has_exactly_spec_roles():
    assert {k for k, *_ in JOB_ROLES} == set(SPEC_TABLE)


def test_seed_fills_all_rows_and_keeps_admin_changes(s):
    seed_job_role_permissions(s)
    assert s.query(JobRolePermission).count() == len(JOB_ROLES) * len(ALL_ACTIONS)
    row = s.query(JobRolePermission).filter_by(job_role="end_user.viewer", action="download").one()
    row.allowed = True; s.commit()
    seed_job_role_permissions(s)
    invalidate_role_actions_cache()
    assert "download" in role_actions(s, "end_user.viewer")


def test_unknown_job_role_has_no_actions(s):
    assert role_actions(s, "end_user.secretary") == frozenset()
    assert role_actions(s, None) == frozenset()


def test_level_actions():
    assert LEVEL_ACTIONS["stream_only"] == frozenset({"view"})
    assert LEVEL_ACTIONS["photos_stream"] == frozenset({"view", "stream", "download", "timelapse", "link"})
    assert LEVEL_ACTIONS["full"] == LEVEL_ACTIONS["photos_stream"] | {"settings", "control"}
    assert "device" not in LEVEL_ACTIONS["full"] and "engineering" not in LEVEL_ACTIONS["full"]
    assert GUEST_ACTIONS == frozenset({"view", "stream", "download"})


def test_cap_level():
    assert cap_level("full", "photos_stream") == "photos_stream"
    assert cap_level("stream_only", "photos_stream") == "stream_only"


from permissions.catalog import TIER_FORBIDDEN, TIER_LEGACY_ROLE


def test_tier_forbidden():
    assert TIER_FORBIDDEN["admin"] == frozenset()
    assert TIER_FORBIDDEN["reseller"] == frozenset({"engineering"})
    assert TIER_FORBIDDEN["end_user"] == frozenset({"engineering", "device", "grant"})


def test_templates_respect_tier_forbidden():
    for key, tier, _label, acts in JOB_ROLES:
        assert not (acts & TIER_FORBIDDEN[tier]), key


def test_tier_legacy_role():
    assert TIER_LEGACY_ROLE == {"admin": "symotus_admin", "reseller": "reseller", "end_user": "end_user"}
