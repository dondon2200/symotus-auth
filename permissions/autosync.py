"""S6 雙寫：動到 camera_access 的交易 commit 後，背景跑一次既有同步（規格 §6）。

- session 事件記下「這次交易動到 camera_access，或新增 User／改 User 的 role、is_active、reseller_id」（含 ORM 物件與 bulk delete／update）。
- commit 後排程；DEBOUNCE_SECONDS 內多次觸發只跑一次。交易沒 commit 就結束（rollback）會清掉標記。
- 同步自己的 session（info["perm_sync"]）不觸發，避免迴圈。
- legacy 模式不排程（只在交易真的動到 camera_access 時讀一次有快取的模式）；shadow／new 都跑。
- 同一時間最多一個同步在跑：執行中又有 commit，結束後再排一次，不會漏掉更新；
  同步被 advisory lock 擋下（每小時同步或手動同步正在跑）時也再排一次。
- 背景計時器執行緒用 sync_session_factory 自己開 session，不碰請求的 session；
  例外只記 log，不影響之後的排程。
"""
import logging
import threading
import time

from sqlalchemy import event
from sqlalchemy.orm import Session

import permissions.settings as perm_settings
from sqlalchemy import inspect as sa_inspect

from models import CameraAccess, User

logger = logging.getLogger(__name__)
DEBOUNCE_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0   # 撞 advisory lock 時指數退避的上限
_FLAG = "perm_access_dirty"
_SYNC_MARK = "perm_sync"

_lock = threading.Lock()
_timer = None          # 排隊中的計時器（尚未開始執行）
_running = False       # 有同步正在執行
_rerun = False         # 執行中又被觸發，結束後要再排一次
_backoff = None        # 連續撞鎖時下一次的延遲；None＝未撞鎖（用 DEBOUNCE_SECONDS）
_idle = threading.Event()  # 沒有排隊也沒有執行中時為 set（測試等待用）
_idle.set()
_installed = False


def _touches_access(objs) -> bool:
    return any(isinstance(o, CameraAccess) for o in objs)


# User 這些欄位變動會影響 users.org_id 的歸屬，要觸發同步；其他欄位（如 last_login）不觸發
_USER_ORG_COLS = ("role", "is_active", "reseller_id")


def _touches_user_org(session) -> bool:
    """新增 User，或既有 User 的 role／is_active／reseller_id 有變更。"""
    if any(isinstance(o, User) for o in session.new):
        return True
    for o in session.dirty:
        if isinstance(o, User):
            attrs = sa_inspect(o).attrs
            if any(attrs[c].history.has_changes() for c in _USER_ORG_COLS):
                return True
    return False


def _after_flush(session, flush_context):
    # after_flush 時 new／dirty／deleted 仍是 flush 前的內容
    if session.info.get(_SYNC_MARK):
        return
    if _touches_access(session.new) or _touches_access(session.dirty) or _touches_access(session.deleted)             or _touches_user_org(session):
        session.info[_FLAG] = True


def _do_orm_execute(state):
    if state.session.info.get(_SYNC_MARK):
        return
    if (state.is_delete or state.is_update) and state.bind_mapper is not None \
            and state.bind_mapper.class_ is CameraAccess:
        state.session.info[_FLAG] = True


def _after_commit(session):
    # 先 pop 標記再讀模式：沒動到 camera_access 的 commit 完全不多做事
    if session.info.pop(_FLAG, False) and perm_settings.get_engine_mode() in ("shadow", "new"):
        _schedule()


def _after_transaction_end(session, transaction):
    # 最外層交易結束時清標記：commit 已在 after_commit 取走；rollback 的則在這裡丟掉。
    # 不用 after_rollback：SAVEPOINT 回滾也會觸發它，會誤清外層交易的標記。
    if transaction.parent is None:
        session.info.pop(_FLAG, None)


def _run_sync() -> bool:
    """跑一次同步；回傳 True 表示被 advisory lock 擋下，需要再排一次。"""
    from permissions.sync import sync_once
    try:
        report = sync_once()
    except Exception:
        logger.exception("permission autosync 失敗（每小時同步會補上）")
        return False
    return bool(report is not None and any(
        getattr(c, "kind", None) == "sync_in_progress" for c in report.conflicts))


def _run_once() -> bool:
    try:
        return _run_sync() is True
    except Exception:  # _run_sync 已攔截；這層防止任何意外讓排程狀態卡住
        logger.exception("permission autosync 失敗（每小時同步會補上）")
        return False


def _start_timer_locked(delay=None):
    """排一個計時器；啟動失敗（例如執行緒開不出來）只記 log，不丟回 after_commit。"""
    global _timer
    try:
        t = threading.Timer(DEBOUNCE_SECONDS if delay is None else delay, _fire)
        t.args = (t,)
        t.daemon = True
        _timer = t
        _idle.clear()
        t.start()
    except Exception:
        _timer = None
        if not _running:
            _idle.set()
        logger.exception("permission autosync 排程失敗（每小時同步會補上）")


def _finish_locked(retry: bool):
    """retry＝這次撞到 advisory lock：指數退避 1→2→4…秒，上限 MAX_BACKOFF_SECONDS；成功一次就歸回。"""
    global _running, _rerun, _backoff
    _running = False
    if retry:
        _backoff = min((_backoff or DEBOUNCE_SECONDS) * 2, MAX_BACKOFF_SECONDS)
    else:
        _backoff = None
    if _rerun or retry:
        _rerun = False
        _start_timer_locked(_backoff)
    elif _timer is None:
        _idle.set()


def _fire(t):
    global _timer, _running
    with _lock:
        if _timer is not t:   # 已被 flush_pending_for_tests 取走
            return
        _timer, _running = None, True
    retry = _run_once()
    with _lock:
        _finish_locked(retry)


def _schedule():
    global _rerun
    with _lock:
        if _running:
            _rerun = True
            return
        if _timer is not None:
            return
        _start_timer_locked()


def flush_pending_for_tests():
    """測試用：有排隊中的同步就立刻在呼叫端同步執行，直到沒有排隊也沒有執行中。"""
    global _timer, _running
    for _ in range(1000):
        with _lock:
            t = _timer
            if t is None and not _running:
                _idle.set()
                return
            take = t is not None and not _running
            if take:
                _timer, _running = None, True
        if take:
            t.cancel()
            retry = _run_once()
            with _lock:
                _finish_locked(retry)
        else:
            time.sleep(0.01)  # 背景執行緒正在跑，等它結束


def wait_idle_for_tests(timeout: float) -> bool:
    """測試用：等背景計時器與執行中的同步全部結束。"""
    return _idle.wait(timeout)


def install():
    """註冊 session 事件；重複呼叫無害。"""
    global _installed
    if _installed:
        return
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "do_orm_execute", _do_orm_execute)
    event.listen(Session, "after_commit", _after_commit)
    event.listen(Session, "after_transaction_end", _after_transaction_end)
    _installed = True


def uninstall_for_tests():
    """測試用：移除事件並重設狀態，不讓監聽器影響其他測試。"""
    global _installed, _timer, _running, _rerun, _backoff
    if _installed:
        event.remove(Session, "after_flush", _after_flush)
        event.remove(Session, "do_orm_execute", _do_orm_execute)
        event.remove(Session, "after_commit", _after_commit)
        event.remove(Session, "after_transaction_end", _after_transaction_end)
        _installed = False
    with _lock:
        if _timer is not None:
            _timer.cancel()
        _timer, _running, _rerun, _backoff = None, False, False, None
        _idle.set()
