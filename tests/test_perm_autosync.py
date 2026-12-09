"""S6：動到 camera_access 的 commit 觸發一次同步。"""
import threading

import pytest
import permissions.autosync as autosync
import permissions.settings as ps
import permissions.sync as sync_mod
from models import CameraAccess, GuestGrant
from policies import invalidate_cache
from tests.perm_helpers import make_factory, add_user, add_access


def _teardown():
    """不讓排隊中的計時器或事件監聽留到下一個測試。"""
    autosync.flush_pending_for_tests()
    autosync.uninstall_for_tests()
    ps.invalidate()


@pytest.fixture()
def env(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    monkeypatch.setattr(sync_mod, "sync_session_factory", factory)
    calls = []
    monkeypatch.setattr(autosync, "_run_sync", lambda: calls.append(1))
    autosync.install(); ps.invalidate()
    s = factory(); yield dict(s=s, calls=calls); s.close(); _teardown()


@pytest.mark.parametrize("mode,expected", [("legacy", 0), ("shadow", 1), ("new", 1)])
def test_commit_touching_access_triggers(env, mode, expected):
    ps.set_engine_mode(env["s"], mode)
    add_access(env["s"], 7, add_user(env["s"], 1), 99)
    autosync.flush_pending_for_tests()
    assert len(env["calls"]) == expected


def test_unrelated_commit_does_not_trigger(env):
    ps.set_engine_mode(env["s"], "shadow")
    env["s"].commit()
    autosync.flush_pending_for_tests()
    assert env["calls"] == []


def test_new_user_insert_triggers(env):
    ps.set_engine_mode(env["s"], "shadow")
    add_user(env["s"], 1)
    autosync.flush_pending_for_tests()
    assert len(env["calls"]) == 1


@pytest.mark.parametrize("col,val", [("role", "reseller"), ("is_active", False), ("reseller_id", 5)])
def test_user_org_column_change_triggers(env, col, val):
    ps.set_engine_mode(env["s"], "shadow")
    u = add_user(env["s"], 1)
    autosync.flush_pending_for_tests(); env["calls"].clear()
    setattr(u, col, val)
    env["s"].commit()
    autosync.flush_pending_for_tests()
    assert len(env["calls"]) == 1


def test_user_unrelated_column_change_does_not_trigger(env):
    ps.set_engine_mode(env["s"], "shadow")
    u = add_user(env["s"], 1)
    autosync.flush_pending_for_tests(); env["calls"].clear()
    u.username = "renamed"
    env["s"].commit()
    autosync.flush_pending_for_tests()
    assert env["calls"] == []


def test_sync_session_user_write_ignored(env):
    ps.set_engine_mode(env["s"], "shadow")
    u = add_user(env["s"], 1)
    autosync.flush_pending_for_tests(); env["calls"].clear()
    env["s"].info["perm_sync"] = True
    u.role = "reseller"
    add_user(env["s"], 2)
    autosync.flush_pending_for_tests()
    assert env["calls"] == []


def test_bulk_delete_triggers(env):
    ps.set_engine_mode(env["s"], "shadow")
    add_access(env["s"], 7, add_user(env["s"], 1), 99)
    autosync.flush_pending_for_tests(); env["calls"].clear()
    env["s"].query(CameraAccess).filter(CameraAccess.camera_id == 7).delete(synchronize_session=False)
    env["s"].commit()
    autosync.flush_pending_for_tests()
    assert len(env["calls"]) == 1


def test_bulk_update_triggers(env):
    ps.set_engine_mode(env["s"], "shadow")
    add_access(env["s"], 7, add_user(env["s"], 1), 99)
    autosync.flush_pending_for_tests(); env["calls"].clear()
    env["s"].query(CameraAccess).filter(CameraAccess.camera_id == 7).update(
        {"permission_level": "stream_only"}, synchronize_session=False)
    env["s"].commit()
    autosync.flush_pending_for_tests()
    assert len(env["calls"]) == 1


def test_many_commits_debounced_to_one(env):
    ps.set_engine_mode(env["s"], "shadow")
    for i in range(1, 4):
        add_access(env["s"], 7, add_user(env["s"], i), 99)
    autosync.flush_pending_for_tests()
    assert len(env["calls"]) == 1


def test_rollback_does_not_trigger(env):
    ps.set_engine_mode(env["s"], "shadow")
    u = add_user(env["s"], 1)
    autosync.flush_pending_for_tests(); env["calls"].clear()
    env["s"].add(CameraAccess(camera_id=7, user_id=u.id, granted_by=99, permission_level="full"))
    env["s"].flush(); env["s"].rollback()
    autosync.flush_pending_for_tests()
    assert env["calls"] == []


def test_sync_session_commit_ignored(env):
    """同步自己的 session（info["perm_sync"]）動到 camera_access 也不觸發，避免迴圈。"""
    ps.set_engine_mode(env["s"], "shadow")
    u = add_user(env["s"], 1)
    autosync.flush_pending_for_tests(); env["calls"].clear()
    env["s"].info["perm_sync"] = True
    add_access(env["s"], 7, u, 99)
    autosync.flush_pending_for_tests()
    assert env["calls"] == []


# ---- 背景計時器的併發行為（縮短 debounce，實際讓 Timer 執行緒跑） ----

@pytest.fixture()
def timed(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    monkeypatch.setattr(sync_mod, "sync_session_factory", factory)
    monkeypatch.setattr(autosync, "DEBOUNCE_SECONDS", 0.05)
    autosync.install(); ps.invalidate()
    s = factory(); ps.set_engine_mode(s, "shadow")
    yield dict(s=s, monkeypatch=monkeypatch)
    s.close(); _teardown()


def test_background_timer_runs_once(timed):
    done = threading.Event()
    calls = []
    timed["monkeypatch"].setattr(autosync, "_run_sync", lambda: (calls.append(1), done.set()))
    add_access(timed["s"], 7, add_user(timed["s"], 1), 99)
    assert done.wait(2)
    autosync.wait_idle_for_tests(2)
    assert calls == [1]


def test_commit_during_running_sync_schedules_another(timed):
    """同步執行中又有 commit：結束後要再跑一次（不能漏掉更新），且兩次不重疊。"""
    started, release = threading.Event(), threading.Event()
    calls, active, overlap = [], [0], []

    def slow():
        active[0] += 1
        if active[0] > 1:
            overlap.append(1)
        calls.append(1)
        if len(calls) == 1:
            started.set()
            release.wait(2)
        active[0] -= 1

    timed["monkeypatch"].setattr(autosync, "_run_sync", slow)
    u = add_user(timed["s"], 1)
    add_access(timed["s"], 7, u, 99)
    assert started.wait(2)
    add_access(timed["s"], 8, u, 99)       # 第一次同步還在跑
    release.set()
    autosync.wait_idle_for_tests(2)
    assert len(calls) == 2 and overlap == []


def test_exception_in_sync_does_not_stop_future_runs(timed, caplog):
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("db down")

    timed["monkeypatch"].setattr(sync_mod, "sync_once", boom)
    with caplog.at_level("ERROR", logger="permissions.autosync"):
        u = add_user(timed["s"], 1)
        add_access(timed["s"], 7, u, 99)
        assert autosync.wait_idle_for_tests(2) is True
        add_access(timed["s"], 8, u, 99)
        assert autosync.wait_idle_for_tests(2) is True
    assert len(calls) == 2
    assert "permission autosync 失敗" in caplog.text


# ---- 整合：真的跑 reconcile ----

@pytest.fixture()
def real(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    monkeypatch.setattr(sync_mod, "sync_session_factory", factory)
    invalidate_cache()
    autosync.install(); ps.invalidate()
    s = factory()
    yield s
    s.close(); _teardown(); invalidate_cache()


def test_invitation_accept_and_revoke_sync_guest_grant(real):
    from routers.invitations import CreateInvitationBody, accept_invitation, cancel_invitation, create_invitation
    s = real
    ps.set_engine_mode(s, "shadow")
    owner = add_user(s, 1, "reseller", username="owner")
    add_access(s, 7, owner, owner.id, "full")
    guest = add_user(s, 2, "end_user", username="guest")
    autosync.flush_pending_for_tests()

    body = CreateInvitationBody(camera_id=7, camera_name="cam7", permission_level="photos_stream")
    inv = create_invitation(body, db=s, current_user=owner)
    accept_invitation(inv["token"], db=s, current_user=guest)
    autosync.flush_pending_for_tests()
    s.expire_all()
    g = s.query(GuestGrant).filter_by(camera_id=7, user_id=guest.id).one()
    assert g.revoked_at is None and g.level == "photos_stream" and g.invitation_id == inv["id"]

    cancel_invitation(inv["id"], db=s, current_user=owner)
    autosync.flush_pending_for_tests()
    s.expire_all()
    g = s.query(GuestGrant).filter_by(camera_id=7, user_id=guest.id).one()
    assert g.revoked_at is not None


def test_sync_once_runs_in_new_mode_and_marks_session(real, monkeypatch):
    """S6：new 模式也持續同步；同步用的 session 帶 perm_sync 標記。"""
    seen = []
    orig = sync_mod.reconcile
    monkeypatch.setattr(sync_mod, "reconcile", lambda db, **kw: (seen.append(db.info.get("perm_sync")), orig(db, **kw))[1])
    ps.set_engine_mode(real, "new")
    add_user(real, 1, "reseller")
    assert sync_mod.sync_once() is not None
    assert seen == [True]


def test_savepoint_rollback_keeps_outer_flag(env):
    """SAVEPOINT 回滾不可清掉外層交易已記下的變動。"""
    ps.set_engine_mode(env["s"], "shadow")
    u = add_user(env["s"], 1)
    s = env["s"]
    s.add(CameraAccess(camera_id=7, user_id=u.id, granted_by=99, permission_level="full"))
    s.flush()
    sp = s.begin_nested()
    add_user_obj = type(u)(id=2, username="u2", email="u2@x.com", role="end_user", is_active=True)
    s.add(add_user_obj); s.flush(); sp.rollback()
    s.commit()
    autosync.flush_pending_for_tests()
    assert len(env["calls"]) == 1


# ---- 撞 advisory lock：指數退避、不產生衝突警告；Timer 啟動失敗不外丟 ----

class _FakeTimer:
    """不真的啟動執行緒，只記下延遲，讓測試手動觸發。"""
    made = []

    def __init__(self, interval, fn):
        self.interval, self.fn, self.args, self.daemon = interval, fn, (), False
        _FakeTimer.made.append(self)

    def start(self):
        pass

    def cancel(self):
        pass


def test_lock_contention_backs_off_exponentially_with_cap(env, monkeypatch):
    _FakeTimer.made = []
    monkeypatch.setattr(autosync.threading, "Timer", _FakeTimer)
    results = iter([True] * 7 + [False, True])   # 連撞 7 次 → 成功 → 再撞一次
    monkeypatch.setattr(autosync, "_run_sync", lambda: next(results))
    fire = lambda: (lambda t: t.fn(*t.args))(_FakeTimer.made[-1])
    autosync._schedule()
    for _ in range(8):
        fire()                      # 7 次撞鎖後第 8 次成功，不再排程
    assert autosync._timer is None
    autosync._schedule()            # 成功後的新 commit：延遲歸回 1 秒
    fire()                          # 又撞鎖：從 2 秒重新退避
    delays = [t.interval for t in _FakeTimer.made]
    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0, 1.0, 2.0]
    autosync.uninstall_for_tests(); autosync.install()


def test_lock_skip_logs_no_conflict_warning(env, monkeypatch, caplog):
    ps.set_engine_mode(env["s"], "shadow")
    monkeypatch.setattr(sync_mod, "_try_sync_lock", lambda db: False)
    with caplog.at_level("DEBUG", logger="permissions.sync"):
        report = sync_mod.sync_once()
    assert [c.kind for c in report.conflicts] == ["sync_in_progress"]
    assert [r for r in caplog.records if r.name == "permissions.sync" and r.levelno >= 20] == []


def test_run_sync_reports_lock_skip_as_retry(env, monkeypatch):
    monkeypatch.undo()
    factory = make_factory()
    monkeypatch.setattr(ps, "session_factory", factory)
    monkeypatch.setattr(sync_mod, "sync_session_factory", factory)
    s = factory(); ps.set_engine_mode(s, "shadow"); s.close()
    monkeypatch.setattr(sync_mod, "_try_sync_lock", lambda db: False)
    assert autosync._run_sync() is True


def test_timer_start_failure_does_not_raise_into_commit(env, monkeypatch, caplog):
    class Broken(_FakeTimer):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(autosync.threading, "Timer", Broken)
    ps.set_engine_mode(env["s"], "shadow")
    with caplog.at_level("ERROR", logger="permissions.autosync"):
        add_access(env["s"], 7, add_user(env["s"], 1), 99)   # commit 不可因此丟例外
    assert "permission autosync 排程失敗" in caplog.text
    assert autosync._timer is None and autosync.wait_idle_for_tests(0) is True
