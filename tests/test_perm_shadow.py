"""影子比對（規格 §6）：舊規則決定放行與否，新規則只記差異。"""
import pytest
from fastapi import HTTPException

import permissions.settings as ps
from models import PermissionDiff, PermissionSetting
from permissions.catalog import invalidate_role_actions_cache
from permissions.shadow import compare, reset_throttle, shadow_gate
from permissions.writes import create_org, set_member, set_ownership
from services.billing_v2 import invalidate_lock_cache
from tests.perm_helpers import make_factory, add_user

CAM = 7


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    ps.invalidate(); reset_throttle(); invalidate_role_actions_cache(); invalidate_lock_cache()
    s = factory()
    org = create_org(s, "甲代理", "reseller")
    set_ownership(s, CAM, org.id)
    owner = add_user(s, 1, "reseller")
    set_member(s, owner, org, "reseller.manager")
    stranger = add_user(s, 2, "reseller")
    s.commit()
    yield dict(s=s, owner=owner, stranger=stranger)
    s.close()
    ps.invalidate(); reset_throttle()


def _shadow(s):
    ps.set_engine_mode(s, "shadow")


def _diffs(s):
    s.expire_all()
    return s.query(PermissionDiff).all()


def test_default_mode_is_legacy(env):
    assert ps.get_engine_mode() == "legacy"


def test_set_mode_rejects_unknown(env):
    with pytest.raises(ValueError):
        ps.set_engine_mode(env["s"], "bogus")


def test_legacy_mode_records_nothing(env):
    with pytest.raises(HTTPException):
        with shadow_gate(env["owner"], "view", CAM):
            raise HTTPException(403, "舊規則拒絕")
    assert _diffs(env["s"]) == []


def test_looser_new_rule_recorded_and_exception_kept(env):
    _shadow(env["s"])
    with pytest.raises(HTTPException) as e:
        with shadow_gate(env["owner"], "settings", CAM, path="PUT /cameras/7/timesnap"):
            raise HTTPException(403, "舊規則拒絕")
    assert e.value.status_code == 403
    [d] = _diffs(env["s"])
    assert (d.legacy_result, d.new_result, d.action, d.camera_id) == ("deny", "allow", "settings", CAM)
    assert d.path == "PUT /cameras/7/timesnap" and d.reason.startswith("owner_reseller:")


def test_stricter_new_rule_recorded(env):
    _shadow(env["s"])
    with shadow_gate(env["stranger"], "view", CAM):
        pass
    [d] = _diffs(env["s"])
    assert (d.legacy_result, d.new_result) == ("allow", "deny") and "no_relation" in d.reason


def test_same_result_records_nothing(env):
    _shadow(env["s"])
    with shadow_gate(env["owner"], "view", CAM):
        pass
    assert _diffs(env["s"]) == []


def test_non_permission_errors_not_compared(env):
    _shadow(env["s"])
    with pytest.raises(HTTPException):
        with shadow_gate(env["stranger"], "view", CAM):
            raise HTTPException(502, "Camera Backend 掛了")
    assert _diffs(env["s"]) == []


def test_throttled_within_an_hour(env):
    _shadow(env["s"])
    for t in (1000.0, 1500.0, 2000.0):
        compare(env["stranger"].id, "view", CAM, True, now=t)
    [d] = _diffs(env["s"])
    assert d.hits == 1
    compare(env["stranger"].id, "view", CAM, True, now=1000.0 + 3600)
    [d] = _diffs(env["s"])
    assert d.hits == 4   # 第一筆 1 ＋ 節流期間累積 2 ＋ 這次 1


def test_new_rule_exception_recorded_as_error(env, monkeypatch):
    import permissions.shadow as sh
    def boom(*a, **k):
        raise RuntimeError("壞掉了")
    monkeypatch.setattr("permissions.decide.can", boom)
    _shadow(env["s"])
    with shadow_gate(env["owner"], "view", CAM):
        pass                          # 請求本身不受影響
    [d] = _diffs(env["s"])
    assert d.new_result == "error" and "壞掉了" in d.reason


def test_org_action_uses_can_org(env):
    _shadow(env["s"])
    with pytest.raises(HTTPException):
        with shadow_gate(env["owner"], "pair", None, path="POST /cameras"):
            raise HTTPException(403, "舊規則拒絕")
    [d] = _diffs(env["s"])
    assert (d.camera_id, d.action, d.new_result) == (0, "pair", "allow")


def test_mode_cached_but_invalidated_on_set(env):
    assert ps.get_engine_mode() == "legacy"
    env["s"].add(PermissionSetting(key="engine_mode", value="shadow")); env["s"].commit()
    assert ps.get_engine_mode() == "legacy"   # 30 秒快取
    ps.invalidate()
    assert ps.get_engine_mode() == "shadow"


def test_failed_write_keeps_hits_and_retries(env, monkeypatch):
    """寫入失敗：不丟例外、不留列；次數保留，下次同一時間點重試成功且 hits == 2。"""
    factory = ps.session_factory
    state = {"fail": True}

    def flaky():
        s = factory()
        orig = s.commit

        def commit():
            if state["fail"]:
                state["fail"] = False
                raise RuntimeError("commit 壞了")
            return orig()
        s.commit = commit
        return s

    monkeypatch.setattr(ps, "session_factory", flaky)
    _shadow(env["s"])
    compare(env["stranger"].id, "view", CAM, True, now=5000.0)   # 不應丟例外
    assert _diffs(env["s"]) == []
    compare(env["stranger"].id, "view", CAM, True, now=5000.0)
    [d] = _diffs(env["s"])
    assert d.hits == 2


def test_old_throttle_keys_pruned(env, monkeypatch):
    import permissions.shadow as sh
    monkeypatch.setattr(sh, "MAX_THROTTLE_KEYS", 3)
    _shadow(env["s"])
    with sh._lock:
        for i in range(5):
            k = (900 + i, 1, "view", "allow", "deny")
            sh._last_written[k] = 0.0
            sh._pending[k] = 2
    fresh = (950, 1, "view", "allow", "deny")
    with sh._lock:
        sh._last_written[fresh] = 10_000.0 - 10
    compare(env["stranger"].id, "view", CAM, True, now=10_000.0)
    assert fresh in sh._last_written
    del sh._last_written[fresh]
    assert not any(k[0] >= 900 for k in sh._last_written)
    assert not any(k[0] >= 900 for k in sh._pending)
    assert (env["stranger"].id, CAM, "view", "allow", "deny") in sh._last_written


def test_404_counts_as_legacy_deny(env):
    _shadow(env["s"])
    with pytest.raises(HTTPException):
        with shadow_gate(env["owner"], "settings", CAM):
            raise HTTPException(404, "找不到")
    [d] = _diffs(env["s"])
    assert (d.legacy_result, d.new_result) == ("deny", "allow")


def test_mode_falls_back_to_legacy_when_factory_raises(env, monkeypatch):
    def boom():
        raise RuntimeError("連不上")
    monkeypatch.setattr(ps, "session_factory", boom)
    ps.invalidate()
    assert ps.get_engine_mode() == "legacy"


def test_pool_timeout_not_recorded_as_error(env, monkeypatch, caplog):
    import sqlalchemy.exc as sa_exc
    factory = ps.session_factory

    def broken():
        s = factory()

        def conn(*a, **k):
            raise sa_exc.TimeoutError("pool 逾時")
        s.connection = conn
        return s
    monkeypatch.setattr(ps, "session_factory", broken)
    _shadow(env["s"])
    compare(env["stranger"].id, "view", CAM, True, now=1.0)   # 不丟例外
    assert _diffs(env["s"]) == []


def test_db_error_in_rule_not_recorded_as_error(env, monkeypatch):
    import sqlalchemy.exc as sa_exc
    import permissions.shadow as sh

    def boom(*a, **k):
        raise sa_exc.OperationalError("select", {}, Exception("連線斷了"))
    monkeypatch.setattr("permissions.decide.can", boom)
    _shadow(env["s"])
    compare(env["owner"].id, "view", CAM, True, now=1.0)
    assert _diffs(env["s"]) == []


def test_programming_error_in_rule_recorded_as_error(env, monkeypatch):
    import sqlalchemy.exc as sa_exc
    import permissions.shadow as sh

    def boom(*a, **k):
        raise sa_exc.ProgrammingError("select", {}, Exception("column org_id does not exist"))
    monkeypatch.setattr("permissions.decide.can", boom)
    _shadow(env["s"])
    compare(env["owner"].id, "view", CAM, True, now=1.0)
    rows = _diffs(env["s"])
    assert len(rows) == 1
    assert rows[0].new_result == "error"
    assert "ProgrammingError" in rows[0].reason


def test_query_phase_failure_returns_hits(env, monkeypatch):
    factory = ps.session_factory
    state = {"fail": True}

    def flaky():
        s = factory()
        orig = s.query

        def query(*a, **k):
            if state["fail"] and a and a[0] is PermissionDiff:
                state["fail"] = False
                raise RuntimeError("query 壞了")
            return orig(*a, **k)
        s.query = query
        return s
    monkeypatch.setattr(ps, "session_factory", flaky)
    _shadow(env["s"])
    compare(env["stranger"].id, "view", CAM, True, now=7000.0)
    assert _diffs(env["s"]) == []
    compare(env["stranger"].id, "view", CAM, True, now=7000.0)
    [d] = _diffs(env["s"])
    assert d.hits == 2


def test_existing_row_incremented_in_sql(env):
    _shadow(env["s"])
    compare(env["stranger"].id, "view", CAM, True, now=1000.0)
    compare(env["stranger"].id, "view", CAM, True, now=1100.0)   # 累積 1
    compare(env["stranger"].id, "view", CAM, True, now=1000.0 + 3600)
    [d] = _diffs(env["s"])
    assert d.hits == 3


def test_mode_keeps_cached_value_when_read_fails(env, monkeypatch):
    import time
    ps._cache["value"], ps._cache["at"] = "shadow", time.time() - 100

    def boom():
        raise RuntimeError("連不上")
    monkeypatch.setattr(ps, "session_factory", boom)
    assert ps.get_engine_mode() == "shadow"
    assert ps._cache["at"] > time.time() - 5


def test_grant_with_camera_uses_can_org(env):
    """授權類閘門同時有相機與目標組織：要走 can_org 的 grant，不能被當成相機動作。"""
    from permissions.writes import add_reseller_customer
    s = env["s"]
    _shadow(s)
    eu = create_org(s, "營造廠", "end_user")
    owner_org_id = env["owner"].org_id
    add_reseller_customer(s, owner_org_id, eu.id); s.commit()
    with pytest.raises(HTTPException):
        with shadow_gate(env["owner"], "grant", CAM, target_org_id=eu.id, path="POST /camera-access"):
            raise HTTPException(403, "舊規則拒絕")
    [d] = _diffs(s)
    assert (d.camera_id, d.action, d.legacy_result, d.new_result) == (CAM, "grant", "deny", "allow")
