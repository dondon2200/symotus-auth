"""相機開機 LINE 通知的訂閱端點。"""
import os

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from models import User
from permissions.engine import can
from permissions.gate import require_perm
from services import camera_backend, notify_prefs

router = APIRouter(prefix="/cameras", tags=["cameras"])

# ── 開機通知共用邏輯 ──────────────────────────────────────────────────────────
async def _is_following_oa(line_id: str) -> bool:
    """檢查用戶是否追蹤官方帳號。LINE API 逾時/錯誤時降級放行（回 True），
    只有明確 404 才判定未追蹤，避免暫時性失敗誤擋既有好友的訂閱（0-b）。"""
    token = os.environ.get("LINE_ACCESS_TOKEN", "")
    if not token:
        return True
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(
                f"https://api.line.me/v2/bot/profile/{line_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
        return r.status_code != 404
    except Exception:
        return True


async def _is_following_oa_any(line_accounts) -> bool:
    """通過任一已綁定 LINE 帳號即算「已加好友」（多對多下不能只看 [0]，
    遷移期常見「舊 OAuth 綁的那支沒加好友，新綁定碼加的那支才有加」）。
    找到第一個 True 就短路，避免對每支 LINE 帳號都打一次 LINE API。"""
    for acc in line_accounts:
        if await _is_following_oa(acc.line_user_id):
            return True
    return False


@router.post("/{camera_id}/notify-subscribe")
async def subscribe_online_notification(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """訂閱相機開機 LINE 通知"""

    def check():
        require_perm(db, current_user, "view", camera_id)   # 看得到相機就能訂閱
        return list(current_user.line_accounts)

    line_accounts = await run_in_threadpool(check)
    if not line_accounts:
        return {"subscribed": False, "needs_line": True, "is_following": False,
                "message": "請先綁定 LINE 帳號"}
    if not await _is_following_oa_any(line_accounts):
        return {"subscribed": False, "needs_line": True, "is_following": False,
                "message": "請先加入官方 LINE 帳號以接收通知"}

    def save():
        notify_prefs.set_pref(db, current_user.id, camera_id, True)
        db.commit()

    await run_in_threadpool(save)

    return {"subscribed": True, "is_following": True, "message": "開機時將透過 LINE 通知您"}


@router.post("/{camera_id}/notify-unsubscribe")
def unsubscribe_online_notification(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取消相機開機 LINE 通知"""
    allowed_ids = camera_backend.get_allowed_camera_ids(current_user, db)
    if allowed_ids is not None and camera_id not in allowed_ids:
        raise HTTPException(403, "無此相機的存取權限")

    notify_prefs.set_pref(db, current_user.id, camera_id, False)
    db.commit()
    return {"subscribed": False, "message": "已取消開機通知"}


@router.get("/{camera_id}/notify-status")
def get_notify_status(
    camera_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查詢此相機的通知訂閱狀態"""
    if not current_user.line_accounts:
        return {"subscribed": False, "needs_line": True}
    return {"subscribed": notify_prefs.is_enabled(db, current_user.id, camera_id)}


def _visible_prefs(db: Session, user: User) -> dict[int, bool]:
    """開關設定裡目前還看得到的相機（授權被收回的相機，設定列會留著但不顯示）。"""
    allowed = camera_backend.get_allowed_camera_ids(user, db)
    prefs = notify_prefs.prefs_of(db, user.id)
    return prefs if allowed is None else {c: on for c, on in prefs.items() if c in set(allowed)}


@router.get("/notify-settings")
def notify_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """集中式通知設定：回傳此用戶已訂閱 / 已退訂的相機清單（P1）。
    相機名稱由前端從 /cameras 取得，這裡只回訂閱狀態，避免重複打 Camera Backend。"""
    if not current_user.line_accounts:
        return {"needs_line": True, "role": current_user.role, "subscribed": [], "suppressed": []}
    prefs = _visible_prefs(db, current_user)
    subscribed = sorted(c for c, on in prefs.items() if on)
    suppressed = sorted(c for c, on in prefs.items() if not on)
    return {"needs_line": False, "role": current_user.role,
            "subscribed": subscribed, "suppressed": suppressed}


@router.post("/notify-bulk")
async def notify_bulk(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """批量開/關開機通知（P1「一鍵全開/全關」）。
    body: {"subscribe": bool, "camera_ids": [int, ...]}。
    camera_ids 由前端帶入（通常為畫面上可見的相機）；會再以權限過濾。"""
    subscribe = bool(body.get("subscribe", True))
    camera_ids = [int(c) for c in (body.get("camera_ids") or [])]
    allowed_ids = await run_in_threadpool(camera_backend.get_allowed_camera_ids, current_user, db)
    if allowed_ids is not None:
        allowed_set = set(allowed_ids)
        camera_ids = [c for c in camera_ids if c in allowed_set]

    if subscribe:
        line_accounts = await run_in_threadpool(lambda: list(current_user.line_accounts))
        if not line_accounts:
            return {"needs_line": True, "message": "請先綁定 LINE 帳號"}
        if not await _is_following_oa_any(line_accounts):
            return {"needs_line": True, "message": "請先加入官方 LINE 帳號以接收通知"}

    def save():
        targets = [c for c in camera_ids if not subscribe or can(db, current_user, "view", c).allowed]   # 含鎖機
        for cam_id in targets:
            notify_prefs.set_pref(db, current_user.id, cam_id, subscribe)
        db.commit()

        result = sorted(c for c, on in _visible_prefs(db, current_user).items() if on)
        return {"ok": True, "subscribed": result, "count": len(targets)}

    return await run_in_threadpool(save)
