"""組織制權限的模式開關（規格 §6；實作調整 1、2）。

存在 permission_settings 表，改了 30 秒內生效，不必重新部署；環境變數 PERMISSION_ENGINE 只是預設值。
本子專案只開放 legacy／shadow，new 在子專案 3 開放。

讀取用獨立 session（session_factory），不碰請求本身的 session：
請求的交易若因這裡的查詢失敗而進入 aborted 狀態，會連帶弄壞那個請求。
"""
import threading
import time

from sqlalchemy.orm import Session

from config import settings
from models import PermissionSetting

ENGINE_KEY = "engine_mode"
ENGINE_MODES = ("legacy", "shadow")
CACHE_TTL = 30

_dedicated = None
_dedicated_lock = threading.Lock()


def _default_factory():
    """專用小連線池，只給影子比對與模式讀取用。

    與請求的連線池分開，影子工作就不會搶光或卡死請求的連線；
    pool_timeout 0.5 秒限制最壞情況的等待；池子只開 2 條，因為容器接近記憶體上限。
    """
    global _dedicated
    if _dedicated is None:
        with _dedicated_lock:  # 雙重檢查，避免並行時建出兩個引擎
            if _dedicated is None:
                from sqlalchemy import create_engine
                from sqlalchemy.orm import sessionmaker
                eng = create_engine(settings.DATABASE_URL, pool_size=2, max_overflow=0,
                                    pool_timeout=0.5, pool_pre_ping=True)
                _dedicated = sessionmaker(bind=eng, autocommit=False, autoflush=False)
    return _dedicated()


session_factory = _default_factory  # 測試會替換成 sessionmaker；呼叫方式都是 session_factory()
_cache: dict = {"at": 0.0, "value": None}


def _default() -> str:
    v = (settings.PERMISSION_ENGINE or "legacy").strip()
    return v if v in ENGINE_MODES else "legacy"


def get_engine_mode() -> str:
    now = time.time()
    if _cache["value"] is not None and now - _cache["at"] <= CACHE_TTL:
        return _cache["value"]
    previous = _cache["value"]
    value = _default()
    try:
        with session_factory() as s:
            row = s.get(PermissionSetting, ENGINE_KEY)
            if row is not None and row.value in ENGINE_MODES:
                value = row.value
    except Exception:
        # 讀不到：已有快取就沿用（只延後下次重讀），沒有才用預設值（legacy＝影子比對不跑，最安全）
        if previous is not None:
            value = previous
    _cache["value"], _cache["at"] = value, now
    return value


def set_engine_mode(db: Session, mode: str, by=None) -> None:
    if mode not in ENGINE_MODES:
        raise ValueError(f"模式只能是 {'／'.join(ENGINE_MODES)}（new 在子專案 3 開放）")
    row = db.get(PermissionSetting, ENGINE_KEY)
    if row is None:
        db.add(PermissionSetting(key=ENGINE_KEY, value=mode, updated_by=by))
    else:
        row.value, row.updated_by = mode, by
    db.commit()
    invalidate()


def invalidate() -> None:
    _cache["value"], _cache["at"] = None, 0.0
