"""Google Drive 授權：換 token、刷新、撤銷、存取使用者的長期憑證。"""
import asyncio
import logging
import time
from datetime import datetime
from typing import Optional

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

from config import settings
from models import GoogleDriveCredential

logger = logging.getLogger(__name__)

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


# ── OAuth：用消費者授權碼換 token、refresh token 續期 ──────────────────────────

async def _exchange_auth_code(auth_code: str, redirect_uri: str = "postmessage") -> dict:
    """用授權碼換 access + refresh token。

    redirect_uri 必須與取得授權碼時所用的一致：
    - GIS popup（舊路徑）：'postmessage'（GIS 慣例，不是 web OAuth 的 redirect URI）
    - 整頁 redirect（新路徑）：settings.GDRIVE_REDIRECT_URI
    """
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(GOOGLE_TOKEN_URL, data={
            "code": auth_code,
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        })
    if r.status_code != 200:
        raise HTTPException(400, f"Google 授權碼交換失敗（{r.status_code}）：{r.text[:200]}")
    return r.json()


class TransientGoogleError(RuntimeError):
    """Google 暫時性錯誤（429/5xx）：不代表授權已死，呼叫端應回 503 而非 409。

    刻意繼承 RuntimeError 是為了與既有的 `_TokenManager` 消費者相容（它們只認得
    RuntimeError）；但任何同時攔截兩者的 try/except，`except TransientGoogleError`
    必須排在 `except RuntimeError` 前面，否則永遠攔不到。
    """


async def _refresh_access_token(refresh_token: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(GOOGLE_TOKEN_URL, data={
            "refresh_token": refresh_token,
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "grant_type": "refresh_token",
        })
    if r.status_code == 429 or r.status_code == 403 or r.status_code >= 500:
        # Google 端暫時不可用（含 403 quota/使用者速率限制)，不代表 refresh token 本身失效
        raise TransientGoogleError(f"Google 暫時無法處理 refresh 請求（{r.status_code}）：{r.text[:200]}")
    if r.status_code != 200:
        # 真正的拒絕（400 invalid_grant、401 等）：refresh token 已死，需要重新同意
        raise RuntimeError(f"refresh token 失效（{r.status_code}）：{r.text[:200]}")
    return r.json()


class _TokenManager:
    """管理單一任務的 access token：將到期時用 refresh token 自動續期（asyncio.Lock 串行化）。

    沒有 refresh token 時只用初始 access token（短任務夠用，~1hr）；過期且無法續期則丟出
    明確錯誤，讓背景任務標記 job 失敗。
    """
    def __init__(self, refresh_token: Optional[str], access_token: Optional[str] = None, expires_in: int = 0):
        self._refresh_token = refresh_token
        self._access_token = access_token
        # 提早 120 秒視為過期，避免邊界 race
        self._expiry = (time.monotonic() + expires_in - 120) if access_token else 0.0
        self._lock = asyncio.Lock()

    async def _do_refresh(self):
        if not self._refresh_token:
            raise RuntimeError("access token 已過期且無 refresh token，無法續期")
        td = await _refresh_access_token(self._refresh_token)
        self._access_token = td["access_token"]
        self._expiry = time.monotonic() + td.get("expires_in", 3600) - 120

    async def get(self) -> str:
        async with self._lock:
            if not self._access_token or time.monotonic() >= self._expiry:
                await self._do_refresh()
            return self._access_token

    async def force_refresh(self) -> str:
        async with self._lock:
            await self._do_refresh()
            return self._access_token


# ── GDrive OAuth：整頁 redirect 授權 ──────────────────────────────────────────

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"


async def _fetch_google_email(access_token: str) -> Optional[str]:
    """取 Google 帳號 email 純粹是為了在前端顯示「已連接 xxx@gmail.com」。
    拿不到不影響授權，回 None 即可。"""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(GOOGLE_USERINFO_URL,
                                 headers={"Authorization": f"Bearer {access_token}"})
        if r.status_code == 200:
            return r.json().get("email")
    except Exception:
        logger.debug("取 Google userinfo 失敗（不影響授權）", exc_info=True)
    return None


def _upsert_drive_credential(db: Session, user_id: int, refresh_token: str,
                                   google_email: Optional[str], scope: Optional[str]) -> None:
    """一位使用者一組憑證：有就更新，沒有才新增。

    再次同意（re-consent）時刻意不撤銷既有的 refresh_token：Google 的 revoke 端點
    撤的是整組 authorization grant，不是單一 token 字串。consent URL 帶了
    prompt=consent，重新同意會核發「同一組 grant」下的新 refresh_token；若在覆寫前
    撤銷舊 token，等於連新拿到的這組 grant 一起拆掉——新 token 寫進 DB 後首次拿
    picker token 就會 invalid_grant → 409 → 前端清空綁定 → 使用者重連 → 無限迴圈。
    只有 disconnect endpoint（使用者主動要求解除綁定）才應該呼叫 _revoke_google_token。
    """
    row = db.query(GoogleDriveCredential).filter(
        GoogleDriveCredential.user_id == user_id
    ).first()
    if row:
        row.refresh_token = refresh_token
        row.google_email = google_email
        row.scope = scope
        row.updated_at = datetime.utcnow()
    else:
        db.add(GoogleDriveCredential(
            user_id=user_id, refresh_token=refresh_token,
            google_email=google_email, scope=scope,
        ))
    db.commit()


GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"


async def _revoke_google_token(token: str) -> None:
    """向 Google 撤銷授權。失敗不擋流程——本地紀錄還是要刪掉。

    log 等級用 warning：撤銷失敗代表舊授權可能仍活在 Google 端（隱私後果），
    不該被 debug 等級悄悄吞掉。
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(GOOGLE_REVOKE_URL, data={"token": token})
    except Exception:
        logger.warning("Google token revoke 失敗（仍會刪除本地憑證）", exc_info=True)


def _get_drive_credential(db: Session, user_id: int) -> Optional[GoogleDriveCredential]:
    return db.query(GoogleDriveCredential).filter(
        GoogleDriveCredential.user_id == user_id
    ).first()
