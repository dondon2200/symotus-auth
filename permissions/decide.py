"""子專案 3：依動作選 can()／can_org()，並把拒絕轉成 HTTP 錯誤（規格 §3.1）。"""
from typing import NoReturn, Optional

from fastapi import HTTPException

from permissions.engine import ORG_LEVEL_ACTIONS, Decision, can, can_org


def decide(db, user, action: str, camera_id: Optional[int] = None,
           target_org_id: Optional[int] = None) -> Decision:
    if camera_id is None or action in ORG_LEVEL_ACTIONS:
        # 組織動作（grant 同時要相機與目標組織）一律走 can_org
        return can_org(db, user, action, target_org_id=target_org_id, camera_id=camera_id)
    return can(db, user, action, camera_id)


def raise_for(d: Decision, camera_id: Optional[int]) -> NoReturn:
    if d.reason == "camera_locked":
        raise HTTPException(403, detail={"code": "CAMERA_LOCKED", "message": "此相機服務已停用"})
    if d.reason == "no_relation" and camera_id is not None:
        raise HTTPException(404, "相機不存在")  # 不洩漏相機存在
    raise HTTPException(403, f"權限不足（{d.reason}）")
