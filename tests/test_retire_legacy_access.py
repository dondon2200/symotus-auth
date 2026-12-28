"""舊授權表 camera_access 的一次性退場（permissions.retire）。"""
import pytest

from config import settings
from models import CameraAccess, Organization, PermissionSetting
from permissions.engine import can
from permissions.retire import RETIRED_KEY, retire_legacy_access
from permissions.writes import active_guest_grant, grant_guest
from tests.perm_helpers import add_access, add_user, make_factory

CAM = 7


@pytest.fixture()
def s():
    s = make_factory()(); yield s; s.close()


def _mode(s, value):
    s.add(PermissionSetting(key="engine_mode", value=value)); s.commit()


def test_last_sync_then_marker(s):
    _mode(s, "new")
    owner, eu = add_user(s, 1, "reseller"), add_user(s, 2, reseller_id=1)
    add_access(s, CAM, owner, owner.id); add_access(s, CAM, eu, owner.id, "photos_stream")
    assert retire_legacy_access(s) is True
    assert s.get(PermissionSetting, RETIRED_KEY).value
    assert can(s, owner, "device", CAM).allowed and can(s, eu, "download", CAM).allowed
    assert s.query(CameraAccess).count() == 2            # 舊表保留，不刪資料


def test_second_start_does_not_touch_new_grants(s):
    """切換後新增的訪客在舊表沒有對應列；重啟時再同步一次就會把他撤銷，所以看到標記必須直接返回。"""
    _mode(s, "new"); retire_legacy_access(s)
    guest = add_user(s, 5); grant_guest(s, CAM, guest.id, "stream_only"); s.commit()
    assert retire_legacy_access(s) is False
    assert active_guest_grant(s, CAM, guest.id) is not None


@pytest.mark.parametrize("mode", ["legacy", "shadow"])
def test_refuses_to_start_when_still_on_old_rules(s, mode):
    _mode(s, mode)
    u = add_user(s, 1, "reseller"); add_access(s, CAM, u, u.id)
    with pytest.raises(RuntimeError, match="engine_mode"):
        retire_legacy_access(s)
    s.rollback()
    assert s.get(PermissionSetting, RETIRED_KEY) is None and s.query(Organization).count() == 0


def test_empty_database_starts_without_engine_mode(s, monkeypatch):
    monkeypatch.setattr(settings, "PERMISSION_ENGINE", "legacy")
    assert retire_legacy_access(s) is True


def test_refuses_when_another_sync_holds_the_lock(s, monkeypatch):
    import permissions.sync as sync
    _mode(s, "new")
    monkeypatch.setattr(sync, "_try_sync_lock", lambda db: False)
    with pytest.raises(RuntimeError):
        retire_legacy_access(s)
    assert s.get(PermissionSetting, RETIRED_KEY) is None
