"""分享資格：某人能把某台相機分享出去的最高等級。所有建立分享連結、接受連結的路徑都先問這裡。

能不能分享看職務與授權的 link 動作（permissions.engine）；上限是自己拿到的等級：
平台成員與負責的二房東是 full，客戶組織是組織拿到的授權等級，訪客不能再分享。
"""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import User
from permissions.catalog import LEVEL_ORDER
from permissions.engine import camera_relation, can

_LEVEL_LABELS = {"full": "全功能管理", "photos_stream": "縮時與下載", "stream_only": "僅預覽觀看"}


def shareable_level(db: Session, user: Optional[User], camera_id: int) -> Optional[str]:
    """回傳 user 能分享出去的最高等級；不能分享回 None。"""
    if user is None or not can(db, user, "link", camera_id).allowed:
        return None
    return camera_relation(db, user, camera_id)[1]


def level_within(requested: str, ceiling: str) -> bool:
    """requested 不高於 ceiling。未知等級一律視為超出。"""
    if requested not in LEVEL_ORDER or ceiling not in LEVEL_ORDER:
        return False
    return LEVEL_ORDER[requested] <= LEVEL_ORDER[ceiling]


def assert_can_share(db: Session, user: Optional[User], camera_id: int, level: str) -> None:
    """不能分享 → 403；分享等級高於自己 → 403。"""
    ceiling = shareable_level(db, user, camera_id)
    if ceiling is None:
        raise HTTPException(403, "沒有分享這台相機的權限")
    if not level_within(level, ceiling):
        raise HTTPException(
            403, f"不能分享高於自己授權的等級（你目前是「{_LEVEL_LABELS.get(ceiling, ceiling)}」）")
