"""分享資格：某人能把某台相機分享／授權出去的最高等級。

子專案 1 緊急修補（symotus-frontend docs/superpowers/specs/2026-12-02-org-permission-model-design.md §10 #1）。
修補前各端點各自判斷，reseller 的角色政策 camera.share.own 會蓋過歸屬與等級檢查，
可對任意 camera_id 發連結、自己接受，得到 granted_by==自己 的「擁有者」列。
所有會建立 camera_access 的分享路徑一律先問這裡。

規則：
- symotus_admin：任何相機，最高 full。
- 沒有這台相機的 camera_access 列：不能分享。
- 自我授權列（granted_by==自己，配對時建立）：角色政策 camera.share.own 允許才能分享，上限是該列等級。
- 他人授予的列：不論角色，一律看功能政策 camera.share，上限是該列等級。
"""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import CameraAccess, User
from policies import LEVEL_ORDER, level_allows
from role_policies import ADMIN_ROLE, role_allows

_LEVEL_LABELS = {"full": "全功能管理", "photos_stream": "縮時與下載", "stream_only": "僅預覽觀看"}


def shareable_level(db: Session, user: Optional[User], camera_id: int) -> Optional[str]:
    """回傳 user 能分享出去的最高等級；不能分享回 None。"""
    if user is None or not getattr(user, "is_active", True):  # NULL 視為停用（fail-closed）
        return None
    if user.role == ADMIN_ROLE:
        return "full"
    access = db.query(CameraAccess).filter(
        CameraAccess.camera_id == camera_id,
        CameraAccess.user_id == user.id,
    ).first()
    if access is None:
        return None
    if access.granted_by == user.id:
        return access.permission_level if role_allows(db, "camera.share.own", user) else None
    if level_allows(db, "camera.share", access.permission_level):
        return access.permission_level
    return None


def level_within(requested: str, ceiling: str) -> bool:
    """requested 不高於 ceiling。未知等級一律視為超出。"""
    if requested not in LEVEL_ORDER or ceiling not in LEVEL_ORDER:
        return False
    return LEVEL_ORDER[requested] <= LEVEL_ORDER[ceiling]


def assert_can_share(db: Session, user: Optional[User], camera_id: int, level: str) -> None:
    """不能分享 → 403；分享等級高於自己 → 403。"""
    ceiling = shareable_level(db, user, camera_id)
    if ceiling is None:
        raise HTTPException(403, "需要此相機的分享資格（擁有者或「全功能管理」授權）才能分享")
    if not level_within(level, ceiling):
        raise HTTPException(
            403, f"不能分享高於自己授權的等級（你目前是「{_LEVEL_LABELS.get(ceiling, ceiling)}」）")
