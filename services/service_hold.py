"""暫停訂閱時讓相機停拍、停上傳，恢復時一併恢復（Camera Backend 的 service-hold）。

規格：symotus-frontend/docs/superpowers/specs/2026-10-07-camera-subscription-billing-design.md §6.6

規則：
- 只有「暫停」會停拍。逾期本身、直接結束訂閱都不會。
- 相機不再鎖定時才恢復：恢復服務、解除鎖定、建立新訂閱。暫停中改成結束，停拍維持。
- 先在同一個交易記下「想要的狀態」，再送 Camera Backend；送不到就由背景工作補送。
- 相機離線不算失敗：Camera Backend 會收下要求，等相機上線再套用。
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

import httpx
from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from database import SessionLocal
from models import BillingSubscriptionV2, CameraServiceHold
from permissions.scope import platform_camera_token
from services import camera_backend

logger = logging.getLogger(__name__)

# 按下「暫停」是否立刻停拍。改成 False 就只鎖平台入口，admin 仍可在訂閱頁另外按「停止拍攝」。
HOLD_ON_SUSPEND = True

RETRY_INTERVAL = 60                      # 背景工作多久看一次有沒有要補送的（秒）
MAX_BACKOFF = timedelta(minutes=10)      # 不拉太長：恢復晚到一分鐘就少拍一分鐘

ERR_UNREACHABLE = "UNREACHABLE"          # 連不上或換不到 token：整個 Camera Backend 都有問題
ERR_BACKEND = "BACKEND_ERROR"            # 有回應但沒收下
ERR_NOT_FOUND = "CAMERA_NOT_FOUND"
ERR_NEEDS_FTP = "NEEDS_FTP_SERVER"       # 解除停上傳時查不到原 FTP 位址，要 admin 補填，重送沒有用

# 同一台相機一次只送一個要求，避免「停拍」比後來的「恢復」晚到（auth 是單一行程）
_locks: dict[int, asyncio.Lock] = {}


# ── 記下想要的狀態（呼叫端負責 commit，要和訂閱狀態同一個交易）──────────────

def _request(db: Session, camera_id: int, subscription_id: int, hold: bool) -> None:
    row = db.query(CameraServiceHold).filter(
        CameraServiceHold.camera_id == camera_id).with_for_update().first()
    if row is None:
        row = CameraServiceHold(camera_id=camera_id, version=0)
        db.add(row)
    row.subscription_id = subscription_id
    row.hold = hold
    row.version += 1
    row.requested_at = row.next_attempt_at = datetime.utcnow()
    row.delivered_at = row.last_error = None
    row.attempts = 0
    db.flush()


def request_hold(db: Session, sub: BillingSubscriptionV2) -> None:
    _request(db, sub.camera_id, sub.id, True)


def request_release(db: Session, sub: BillingSubscriptionV2) -> None:
    """相機不再鎖定時呼叫。從沒停拍過、或已經要求恢復的相機不動。

    只認這台相機最新的一份訂閱（和鎖定同一套規則）：動到舊訂閱時不可放開新訂閱的停拍。"""
    newer = db.query(BillingSubscriptionV2.id).filter(
        BillingSubscriptionV2.camera_id == sub.camera_id, BillingSubscriptionV2.id > sub.id).first()
    if newer:
        return
    held = db.query(CameraServiceHold.camera_id).filter(
        CameraServiceHold.camera_id == sub.camera_id, CameraServiceHold.hold == True).first()  # noqa: E712
    if held:
        _request(db, sub.camera_id, sub.id, False)


def request_again(db: Session, sub: BillingSubscriptionV2) -> bool:
    """admin 手動重送。回傳有沒有東西可送；暫停中但沒停拍過的（升級前就暫停的）視為現在要求停拍。"""
    row = db.query(CameraServiceHold).filter(CameraServiceHold.camera_id == sub.camera_id).first()
    if row and row.subscription_id == sub.id and (row.hold or sub.status != "suspended"):
        _request(db, sub.camera_id, sub.id, row.hold)
    elif sub.status == "suspended":
        _request(db, sub.camera_id, sub.id, True)
    else:
        return False
    return True


def _release_orphans() -> None:
    """保險：還在停拍、但訂閱其實已不鎖定的相機，補一個恢復要求（例如退回舊版期間按了恢復）。

    鎖住訂閱列再判斷，才不會和同時進行的「再次暫停」打架。查詢失敗會丟例外，不會誤放。"""
    with SessionLocal() as db:
        held = [r[0] for r in db.query(CameraServiceHold.camera_id).filter(CameraServiceHold.hold == True).all()]  # noqa: E712
        for camera_id in held:
            sub = db.query(BillingSubscriptionV2).filter(BillingSubscriptionV2.camera_id == camera_id).order_by(
                BillingSubscriptionV2.id.desc()).with_for_update().first()
            if sub.status not in ("suspended", "ended") or sub.lock_released_at is not None:
                logger.warning("service_hold: 相機 %s 的訂閱已不鎖定但仍停拍，補送恢復", camera_id)
                request_release(db, sub)
            db.commit()


# ── 查詢 ─────────────────────────────────────────────────────────────

def _iso(ts: Optional[datetime]) -> Optional[str]:
    return ts.isoformat() + "Z" if ts else None


def hold_map(db: Session) -> dict[int, dict]:
    """{subscription_id: {...}}，訂閱 API 附在每份訂閱上。"""
    return {r.subscription_id: {
        "hold": r.hold, "delivered": r.delivered_at is not None, "error": r.last_error,
        "requested_at": _iso(r.requested_at), "delivered_at": _iso(r.delivered_at),
    } for r in db.query(CameraServiceHold).all()}


async def _platform_headers() -> dict:
    db = SessionLocal()
    try:
        token = await platform_camera_token(db)
    finally:
        await run_in_threadpool(db.close)
    return {"Authorization": f"Bearer {token}"}


async def device_status(camera_id: int) -> Optional[dict]:
    """問 Camera Backend：相機實際收到了沒。讀不到回 None。只挑畫面要用的欄位，不轉出原始錯誤字串。"""
    try:
        headers = await _platform_headers()
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}/service-hold",
                                 headers=headers)
        if r.status_code != 200:
            logger.warning("service_hold: 查相機 %s 狀態失敗 HTTP %s", camera_id, r.status_code)
            return None
        body = r.json()
        return {
            "capture": {k: body["stop_capture"][k] for k in ("requested", "status")},
            "upload": {k: body["stop_upload"][k] for k in ("requested", "status")},
            "online": bool(body.get("device_online")),
            # 解除時不會還原、會維持停用的設定，要人工確認
            "unknown_originals": body.get("unknown_originals") or [],
            "needs_restore_ftp_server": bool(body.get("needs_restore_ftp_server")),
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("service_hold: 查相機 %s 狀態失敗：%s", camera_id, e)
        return None


# ── 送達 ─────────────────────────────────────────────────────────────

async def _put(camera_id: int, subscription_id: int, hold: bool, restore_ftp_server: Optional[str]) -> Optional[str]:
    """送一次。成功回 None，失敗回 ERR_*。內容相同可以放心重送（Camera Backend 保證冪等）。"""
    body = {"stop_capture": hold, "stop_upload": hold, "reason": "paused",
            "note": f"訂閱 #{subscription_id} {'暫停' if hold else '恢復'}"}
    if restore_ftp_server and not hold:
        body["restore_ftp_server"] = restore_ftp_server
    try:
        headers = await _platform_headers()
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.put(f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/{camera_id}/service-hold",
                                 headers=headers, json=body)
    except (HTTPException, httpx.HTTPError) as e:
        logger.warning("service_hold: 相機 %s 送不出去：%s", camera_id, e)
        return ERR_UNREACHABLE
    if r.status_code == 200:
        return None
    logger.warning("service_hold: 相機 %s hold=%s 被拒 HTTP %s：%s", camera_id, hold, r.status_code, r.text[:300])
    if r.status_code == 409 and not hold:
        return ERR_NEEDS_FTP
    return ERR_NOT_FOUND if r.status_code == 404 else ERR_BACKEND


def _load(camera_id: int) -> Optional[tuple[int, int, bool]]:
    with SessionLocal() as db:
        r = db.query(CameraServiceHold).filter(CameraServiceHold.camera_id == camera_id).first()
        return (r.version, r.subscription_id, r.hold) if r and r.delivered_at is None else None


def _record(camera_id: int, version: int, error: Optional[str]) -> None:
    with SessionLocal() as db:
        r = db.query(CameraServiceHold).filter(
            CameraServiceHold.camera_id == camera_id, CameraServiceHold.version == version).with_for_update().first()
        if r is None:      # 送的途中要求又改了，結果作廢，由新的要求自己送
            return
        now = datetime.utcnow()
        r.last_error = error
        if error is None:
            r.delivered_at, r.next_attempt_at = now, None
        else:
            r.attempts += 1
            r.next_attempt_at = None if error == ERR_NEEDS_FTP else now + min(
                timedelta(minutes=2 ** min(r.attempts - 1, 10)), MAX_BACKOFF)
        db.commit()


async def deliver(camera_id: int, restore_ftp_server: Optional[str] = None) -> Optional[str]:
    """把目前想要的狀態送給 Camera Backend。已送達就不做事。失敗會排下次補送並回傳 ERR_*。"""
    async with _locks.setdefault(camera_id, asyncio.Lock()):
        job = await run_in_threadpool(_load, camera_id)
        if job is None:
            return None
        version, subscription_id, hold = job
        error = await _put(camera_id, subscription_id, hold, restore_ftp_server)
        await run_in_threadpool(_record, camera_id, version, error)
        return error


def _due() -> list[int]:
    with SessionLocal() as db:
        return [r[0] for r in db.query(CameraServiceHold.camera_id).filter(
            CameraServiceHold.delivered_at.is_(None), CameraServiceHold.next_attempt_at <= datetime.utcnow(),
        ).order_by(CameraServiceHold.hold, CameraServiceHold.next_attempt_at).all()]   # 恢復優先


async def deliver_due() -> None:
    """送出所有到期未送達的要求。連不上就停，剩下的等下一輪，不逐台等逾時。"""
    for camera_id in await run_in_threadpool(_due):
        if await deliver(camera_id) == ERR_UNREACHABLE:
            break


async def start_service_hold_loop() -> None:
    while True:
        try:
            await run_in_threadpool(_release_orphans)
            await deliver_due()
        except Exception as e:  # noqa: BLE001
            logger.error("service_hold: 補送失敗：%s", e)
        await asyncio.sleep(RETRY_INTERVAL)
