"""端點的權限閘門：不允許就丟 HTTP 錯誤，允許就直接返回。

    require_perm(db, user, "settings", camera_id)

動作清單見 permissions/catalog.py；判斷規則見 permissions/engine.py。
"""
from typing import Optional

from permissions.decide import decide, raise_for


def require_perm(db, user, action: str, camera_id: Optional[int] = None, *,
                 target_org_id: Optional[int] = None) -> None:
    d = decide(db, user, action, camera_id, target_org_id)
    if not d.allowed:
        raise_for(d, camera_id)
