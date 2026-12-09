"""影子比對（規格 §6）：舊閘門照常決定放行與否，新規則只記錄差異。

注意：新程式請改用 permissions.gate.perm_gate（new 模式由新規則判斷）；本模組的 shadow_gate 由 perm_gate 內部使用。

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
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as SATimeoutError

import permissions.settings as perm_settings
from models import PermissionDiff, User
from permissions.decide import decide

logger = logging.getLogger(__name__)

THROTTLE_SECONDS = 3600
MAX_THROTTLE_KEYS = 5000
PRUNE_INTERVAL = 60
_last_prune_at = float("-inf")
_lock = threading.Lock()
_last_written: dict = {}
_pending: dict = {}


def reset_throttle() -> None:
    global _last_prune_at
    with _lock:
        _last_prune_at = float("-inf")
        _last_written.clear()
        _pending.clear()


def _evaluate(session, user_id: int, action: str, camera_id: Optional[int], target_org_id: Optional[int]):
    return decide(session, session.get(User, user_id), action, camera_id, target_org_id)


def compare(user_id: int, action: str, camera_id: Optional[int], legacy_allowed: bool, *,
            path: str = "", target_org_id: Optional[int] = None, now: Optional[float] = None) -> None:
    """比對新舊結果，不同就記錄。永不丟例外。"""
    now = time.time() if now is None else now
    try:
        with perm_settings.session_factory() as s:
            try:
                s.connection()  # 先取連線：連不上（含連線池逾時）不是規則問題，不記錄
            except Exception as e:
                logger.warning("permission shadow 取不到連線，略過比對：%s", type(e).__name__)
                return
            try:
                d = _evaluate(s, user_id, action, camera_id, target_org_id)
                new_result = "allow" if d.allowed else "deny"
                reason = f"{d.relation or '-'}:{d.reason}"
            except (OperationalError, InterfaceError, SATimeoutError):
                raise  # 連線類問題（斷線、逾時）不是規則錯誤，交給外層記 log；
                # ProgrammingError／DataError 等 schema 問題要落到下面記成 error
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
    global _last_prune_at
    key = (user_id, camera_id, action, legacy_result, new_result)
    with _lock:
        if len(_last_written) > MAX_THROTTLE_KEYS and now - _last_prune_at >= PRUNE_INTERVAL:
            _last_prune_at = now  # 最多每 60 秒清一次，清掉過期紀錄避免記憶體無限成長
            for k in [k for k, v in _last_written.items() if now - v >= THROTTLE_SECONDS]:
                del _last_written[k]
                _pending.pop(k, None)
        prev = _last_written.get(key)
        if prev is not None and now - prev < THROTTLE_SECONDS:
            _pending[key] = _pending.get(key, 0) + 1
            return
        hits = 1 + _pending.pop(key, 0)
        _last_written[key] = now  # 先佔位：同一時間只有一個寫入者
    try:
        ts = datetime.fromtimestamp(now, timezone.utc).replace(tzinfo=None)
        path_trunc = (path or "")[:300]
        updated = s.query(PermissionDiff).filter_by(
            user_id=user_id, camera_id=camera_id, action=action,
            legacy_result=legacy_result, new_result=new_result).update(
            {PermissionDiff.hits: PermissionDiff.hits + hits, PermissionDiff.last_seen_at: ts,
             PermissionDiff.reason: reason, PermissionDiff.path: path_trunc},
            synchronize_session=False)
        if not updated:
            s.add(PermissionDiff(user_id=user_id, camera_id=camera_id, action=action, path=path_trunc,
                                 legacy_result=legacy_result, new_result=new_result, reason=reason,
                                 first_seen_at=ts, last_seen_at=ts, hits=hits))
        s.commit()
    except Exception:
        with _lock:  # 失敗：還原佔位、次數放回去，下次重試
            if prev is None:
                _last_written.pop(key, None)
            else:
                _last_written[key] = prev
            _pending[key] = _pending.get(key, 0) + hits
        raise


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


def org_id_of(db, user_id) -> Optional[int]:
    """授權類閘門的目標組織：被授權帳號所屬的組織；帳號不存在或 id 格式不對回 None（新規則會判拒絕）。
    服務影子比對與 new 模式的授權閘門（perm_gate 的 target_org_id）：legacy 模式不查庫回 None；
    任何錯誤都回 None（new 模式下 can_org 會回 missing_target 拒絕，等於 fail-closed）。
    新程式的閘門請用 permissions.gate.perm_gate，不要直接用 shadow_gate。"""
    if perm_settings.get_engine_mode() not in ("shadow", "new"):
        return None
    try:
        u = db.query(User).filter(User.id == int(user_id)).first()
        return u.org_id if u else None
    except Exception:
        logger.warning("permission shadow 查目標組織失敗，以 None 比對", exc_info=True)
        return None
