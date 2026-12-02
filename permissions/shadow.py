"""影子比對（規格 §6）：舊閘門照常決定放行與否，新規則只記錄差異。

用法：把既有閘門程式碼包在 `with shadow_gate(current_user, "<動作>", camera_id):` 裡。
- 區塊正常結束 → 舊規則放行；區塊丟出 403／404 的 HTTPException → 舊規則拒絕（例外照常往外丟）。
- 其他例外（例如 502）不是權限判斷，不比對。
- 新規則在獨立 session 裡算，丟例外只記一筆 error，絕不影響請求。
- 同一組（帳號、相機、動作、舊結果、新結果）一小時內只寫一次資料庫，期間次數先累積在記憶體。
"""
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException

import permissions.settings as perm_settings
from models import PermissionDiff, User
from permissions.engine import can, can_org

logger = logging.getLogger(__name__)

THROTTLE_SECONDS = 3600
MAX_THROTTLE_KEYS = 5000
_lock = threading.Lock()
_last_written: dict = {}
_pending: dict = {}


def reset_throttle() -> None:
    with _lock:
        _last_written.clear()
        _pending.clear()


def _evaluate(session, user_id: int, action: str, camera_id: Optional[int], target_org_id: Optional[int]):
    user = session.get(User, user_id)
    if camera_id is None:
        return can_org(session, user, action, target_org_id=target_org_id)
    return can(session, user, action, camera_id)


def compare(user_id: int, action: str, camera_id: Optional[int], legacy_allowed: bool, *,
            path: str = "", target_org_id: Optional[int] = None, now: Optional[float] = None) -> None:
    """比對新舊結果，不同就記錄。永不丟例外。"""
    now = time.time() if now is None else now
    try:
        with perm_settings.session_factory() as s:
            try:
                d = _evaluate(s, user_id, action, camera_id, target_org_id)
                new_result = "allow" if d.allowed else "deny"
                reason = f"{d.relation or '-'}:{d.reason}"
            except Exception as e:  # 新規則出錯：以舊規則為準，只記一筆
                s.rollback()
                new_result, reason = "error", f"{type(e).__name__}: {e}"[:500]
            legacy_result = "allow" if legacy_allowed else "deny"
            if new_result == legacy_result:
                return
            _record(s, user_id, camera_id or 0, action, path, legacy_result, new_result, reason, now)
    except Exception:
        logger.exception("permission shadow compare 失敗（不影響請求）")


def _record(s, user_id, camera_id, action, path, legacy_result, new_result, reason, now) -> None:
    key = (user_id, camera_id, action, legacy_result, new_result)
    with _lock:
        if len(_last_written) > MAX_THROTTLE_KEYS:  # 清掉過期紀錄，避免記憶體無限成長
            for k in [k for k, v in _last_written.items() if now - v >= THROTTLE_SECONDS]:
                del _last_written[k]
                _pending.pop(k, None)
        if now - _last_written.get(key, float("-inf")) < THROTTLE_SECONDS:
            _pending[key] = _pending.get(key, 0) + 1
            return
        hits = 1 + _pending.pop(key, 0)
    ts = datetime.fromtimestamp(now, timezone.utc).replace(tzinfo=None)
    row = s.query(PermissionDiff).filter_by(
        user_id=user_id, camera_id=camera_id, action=action,
        legacy_result=legacy_result, new_result=new_result).first()
    if row is None:
        s.add(PermissionDiff(user_id=user_id, camera_id=camera_id, action=action, path=(path or "")[:300],
                             legacy_result=legacy_result, new_result=new_result, reason=reason,
                             first_seen_at=ts, last_seen_at=ts, hits=hits))
    else:
        row.hits += hits
        row.last_seen_at, row.reason, row.path = ts, reason, (path or "")[:300]
    try:
        s.commit()
    except Exception:
        with _lock:  # 寫入失敗：次數放回去，下次重試
            _pending[key] = _pending.get(key, 0) + hits
        raise
    with _lock:
        _last_written[key] = now


@contextmanager
def shadow_gate(user: User, action: str, camera_id: Optional[int] = None, *,
                path: str = "", target_org_id: Optional[int] = None):
    if perm_settings.get_engine_mode() != "shadow":
        yield
        return
    uid = user.id  # 先取出，避免區塊結束後才觸發 lazy refresh
    try:
        yield
    except HTTPException as e:
        if e.status_code in (403, 404):
            compare(uid, action, camera_id, False, path=path, target_org_id=target_org_id)
        raise
    else:
        compare(uid, action, camera_id, True, path=path, target_org_id=target_org_id)
