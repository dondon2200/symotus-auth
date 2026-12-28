"""舊授權表 camera_access 的一次性退場（子專案 5）。啟動時在 schema 升級之後呼叫。

第一次啟動：確認原本已經在用新規則（engine_mode=new），把舊表最後一次轉進新表，寫下完成標記。
之後的啟動看到標記就直接返回，不再讀舊表。
"""
import logging
from datetime import datetime

from sqlalchemy.orm import Session

from config import settings
from models import CameraAccess, PermissionSetting
from permissions.sync import reconcile

logger = logging.getLogger(__name__)
RETIRED_KEY = "legacy_access_retired_at"


def retire_legacy_access(db: Session) -> bool:
    """回傳這次有沒有執行切換。條件不符或中途失敗就丟例外，服務不啟動、由部署流程退回前一版。"""
    if db.get(PermissionSetting, RETIRED_KEY) is not None:
        return False
    row = db.get(PermissionSetting, "engine_mode")
    mode = (row.value if row is not None else None) or settings.PERMISSION_ENGINE
    if mode != "new" and db.query(CameraAccess.id).first() is not None:
        raise RuntimeError(
            f"這版只支援組織制權限，但資料庫的 engine_mode 是 {mode}。"
            "請先用前一版切到 new 並確認各帳號看到的相機正確，再部署這一版。")
    report = reconcile(db)
    if any(c.kind == "sync_in_progress" for c in report.conflicts):
        raise RuntimeError("另一個權限同步正在執行，無法完成舊授權退場，請重新啟動")
    db.add(PermissionSetting(key=RETIRED_KEY, value=datetime.utcnow().isoformat(timespec="seconds")))
    db.commit()
    for c in report.conflicts:
        logger.warning("舊授權退場：未轉換 kind=%s camera=%s user=%s %s", c.kind, c.camera_id, c.user_id, c.detail)
    logger.info("舊授權表 camera_access 已退場")
    return True
