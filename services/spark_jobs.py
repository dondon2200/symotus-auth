"""與 Spark 縮時服務的往來：查狀態、同步回本地任務、影片串流、完成通知。"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi.concurrency import run_in_threadpool
from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from config import settings
from models import GDriveJob, TimelapsJob
from services.job_notifier import schedule_job_notification

logger = logging.getLogger(__name__)


def _notify_camera_job(db: Session, job: TimelapsJob) -> None:
    """任務轉終態後推 LINE 給建立者。推播只是附帶效果，任何錯誤都不能讓主流程失敗。"""
    try:
        schedule_job_notification(
            db, "camera", job.job_id, job.user_id,
            job.camera_name or job.serial_id or job.job_id,
            (job.status or "").lower(), job.completed_at,
        )
    except Exception:
        logger.warning("job_id=%s: 完成通知排程失敗", job.job_id, exc_info=True)

SPARK_API_URL = settings.SPARK_API_URL
SPARK_API_KEY = settings.SPARK_API_KEY
# 相機縮時 job 查詢時同步 Spark 的上限：單筆逾時短、並發受限，避免列表 API 被拖慢
SPARK_SYNC_TIMEOUT = 6
SPARK_SYNC_CONCURRENCY = 4


# ── 相機縮時：查詢時與 Spark 對齊（供 list_jobs 用）─────────────────────────

def _spark_status_to_local(raw: Optional[str]) -> Optional[str]:
    s = (raw or "").lower()
    if s in ("completed", "done", "success"):
        return "completed"
    if s in ("failed", "error"):
        return "failed"
    if s:
        return "processing"
    return None


def accepts_status(current: Optional[str], incoming: Optional[str]) -> bool:
    """任務目前是 current，能不能改成 incoming。擋掉晚到或亂序的回報把結果改回去。

    completed 是最終結果；failed 之後只接受 completed（Spark 自己重跑成功）。
    使用者續傳 Drive 任務是另一條路，直接改回 pending，不經過這裡。"""
    cur, new = (current or "").lower(), _spark_status_to_local(incoming)
    if cur == "completed":
        return new == "completed"
    if cur == "failed":
        return new in ("completed", "failed")
    return True


def parse_spark_completed_at(raw, now: datetime) -> datetime:
    """把 Spark `GET /jobs/{id}` 回傳的 completed_at 解析成 naive UTC。

    - `raw` 為 None 或無法解析（非字串、格式錯誤）：回退用 `now`（呼叫端應記一筆
      log 說明這筆完成時間是估計值，不是 Spark 回報的真值）。
    - 帶時區資訊的字串（如 "+08:00" 或 "Z"）：換算成 UTC 後再去除 tzinfo，
      維持本專案「DB 一律存 naive UTC」的慣例。
    - 換算後若晚於 `now`（Spark 端鐘飄移），夾在 `now`，避免完成時間跑到未來。
    """
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return min(parsed, now)
        except (ValueError, TypeError):
            pass
    return now


async def _query_spark_job(job_id: str) -> Optional[dict]:
    """查詢單一 Spark job 現況，供 PUT /jobs/{id} 查證終態用。

    查不到／逾時／回錯一律回 None（呼叫端須視為「無法查證」，不得因此寫入
    無法查證的終態）。刻意獨立於 _sync_jobs_with_spark 之外：後者是批次同步
    多個 job、靜默略過錯誤且不回傳細節；這裡只查一筆，呼叫端需要拿到 payload
    本身去比對呼叫端宣稱的值。
    """
    try:
        async with httpx.AsyncClient(timeout=SPARK_SYNC_TIMEOUT) as client:
            r = await client.get(f"{SPARK_API_URL}/jobs/{job_id}",
                                 headers={"x-api-key": SPARK_API_KEY})
        if r.status_code == 200:
            return r.json()
    except Exception:
        logger.debug("Spark 查詢失敗（PUT 終態查證）: job_id=%s", job_id, exc_info=True)
    return None


async def _sync_jobs_with_spark(db: Session, jobs: list) -> None:
    """把未結束的相機縮時 job 與 Spark 現況對齊並寫回 DB（就地更新傳入的 ORM 物件）。

    只碰 status 尚未終結的 job。任何 Spark 錯誤／逾時都靜默略過並保留 DB 原值，
    列表 API 不因外部服務不穩而失敗。
    """
    active = [j for j in jobs if (j.status or "").lower() not in ("completed", "failed")]
    if not active:
        return

    sem = asyncio.Semaphore(SPARK_SYNC_CONCURRENCY)

    async def fetch(job):
        async with sem:
            try:
                async with httpx.AsyncClient(timeout=SPARK_SYNC_TIMEOUT) as client:
                    r = await client.get(f"{SPARK_API_URL}/jobs/{job.job_id}",
                                         headers={"x-api-key": SPARK_API_KEY})
                if r.status_code == 200:
                    return job, r.json()
            except Exception:
                logger.debug("Spark 同步失敗（沿用 DB 值）: job_id=%s", job.job_id, exc_info=True)
            return job, None

    results = await asyncio.gather(*[fetch(j) for j in active])

    def apply():
        changed_any = False
        finished: list = []
        for job, data in results:
            if not data:
                continue
            status = _spark_status_to_local(data.get("status"))
            percent = data.get("percent_complete")
            changed = False
            # 用 lowercase 比較，跟上面 `active` 篩選（.lower()）一致：DB 若混雜
            # 大小寫（如 "Completed"），原本的原字串比較會誤判成「仍在轉態」，
            # 導致每次列表 API 都重寫 completed_at，正是本輪要修的用量日期漂移。
            if status and status != (job.status or "").lower():
                # 這裡本來就是「從非 completed 轉為 completed」的判定，
                # 所以 completed_at 只會在真正轉態時寫入，重複同步到同一結果不會覆蓋。
                if status == "completed":
                    now = datetime.utcnow()
                    raw_completed_at = data.get("completed_at")
                    job.completed_at = parse_spark_completed_at(raw_completed_at, now)
                    if job.completed_at == now:
                        # 代表 raw 缺漏或無法解析，parse_spark_completed_at 回退用了 now。
                        logger.info(
                            "job_id=%s: Spark completed_at 缺漏或無法解析（原始值=%r），"
                            "completed_at 採同步當下時間（估計值）",
                            job.job_id, raw_completed_at,
                        )
                job.status = status
                changed = True
                if status in ("completed", "failed"):
                    finished.append(job)
            # video_duration_secs 不綁在上面的轉態守衛：這條同步路徑不是唯一會先跑到的
            # 路徑（前端 PUT /jobs/{id} 常常更早送達、且不帶這個欄位，把值定成 None）。
            # 用「目前為 None 且 Spark 這次有值」判斷，讓真值有機會補上先到的 None；
            # completed_at 維持原本的轉態守衛語意不變（一旦記錄就不再改）。
            if job.video_duration_secs is None and data.get("video_duration_secs") is not None:
                job.video_duration_secs = data.get("video_duration_secs")
                changed = True
            # 完成時補滿 100%，其餘採 Spark 回報值（只在數字有前進時才寫，避免倒退）
            if status == "completed":
                if job.percent_complete != 100:
                    job.percent_complete = 100
                    changed = True
            elif isinstance(percent, int) and percent > (job.percent_complete or 0):
                job.percent_complete = percent
                changed = True
            for field, value in (("image_count", data.get("image_count")),
                                 ("error_message", data.get("error"))):
                if value is not None and getattr(job, field) != value:
                    setattr(job, field, value)
                    changed = True
            if changed:
                job.updated_at = datetime.utcnow()
                changed_any = True

        if changed_any:
            db.commit()
        # 推播放在 commit 之後：DB 已是終態，就算推播失敗也不會讓列表回應出錯
        for job in finished:
            _notify_camera_job(db, job)

    await run_in_threadpool(apply)


# 影片代理要轉給 Spark 的請求標頭／轉回瀏覽器的回應標頭。
# Range 是 <video> 播放的關鍵：瀏覽器靠它先抓檔頭、拖曳時跳段；沒轉的話每個 Range
# 請求都回 200 整檔，大檔（上萬張的 1080p）會卡在 0:00 等整份下載完。
_VIDEO_FORWARD_REQUEST_HEADERS = ("range", "if-range")
_VIDEO_RELAY_RESPONSE_HEADERS = ("content-length", "content-range", "accept-ranges",
                                 "last-modified", "etag")


async def _stream_spark_video(spark_job_id: str, request: Request, filename: str,
                              inline: bool = False) -> Response:
    """把 Spark 的影片檔串流轉給瀏覽器（支援 Range）。GDrive 下載與公開分享共用。

    inline=True 時用 Content-Disposition: inline，讓 <video> 直接播；否則 attachment 觸發下載。
    """
    upstream = f"{SPARK_API_URL}/jobs/{spark_job_id}/download"
    upstream_headers = {"x-api-key": SPARK_API_KEY}
    for name in _VIDEO_FORWARD_REQUEST_HEADERS:
        if request.headers.get(name):
            upstream_headers[name] = request.headers[name]

    client = httpx.AsyncClient(timeout=None)
    try:
        req = client.build_request("GET", upstream, headers=upstream_headers)
        resp = await client.send(req, stream=True)
    except Exception:
        await client.aclose()
        raise HTTPException(502, "暫時無法取得影片，請稍後再試")
    if resp.status_code == 416:
        # 要求的範圍超出檔尾：照 HTTP 語意回 416，瀏覽器會自行修正，不是 Spark 故障
        content_range = resp.headers.get("content-range")
        await resp.aclose(); await client.aclose()
        return Response(status_code=416,
                        headers={"Content-Range": content_range} if content_range else None)
    if resp.status_code not in (200, 206):
        await resp.aclose(); await client.aclose()
        raise HTTPException(502, f"Spark 取檔失敗（{resp.status_code}）")

    async def body():
        # 串流轉送：影片可能數百 MB，不能整份讀進記憶體再回傳
        try:
            async for chunk in resp.aiter_bytes(1 << 16):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    disposition = "inline" if inline else "attachment"
    headers = {"Content-Disposition": f'{disposition}; filename="{filename}"'}
    for name in _VIDEO_RELAY_RESPONSE_HEADERS:
        if resp.headers.get(name):
            headers[name.title()] = resp.headers[name]
    return StreamingResponse(body(),
                             status_code=resp.status_code,
                             media_type=resp.headers.get("content-type", "video/mp4"),
                             headers=headers)



def _spark_completed_at(spark: dict) -> datetime:
    """Spark 回報的完成時間（ISO，帶 Z）轉 naive UTC；沒有或格式不對就用現在。

    背景同步可能晚幾分鐘才看到終態，用 Spark 自己的時間才準。
    """
    raw = spark.get("completed_at")
    if isinstance(raw, str) and raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except ValueError:
            pass
    return datetime.utcnow()


def _gdrive_status_from_spark(spark: dict, job: GDriveJob) -> str:
    sp = (spark.get("status") or job.status or "").lower()
    if sp in ("completed", "done", "success"):
        return "completed"
    if sp in ("failed", "error"):
        return "failed"
    return "processing"


def _notify_gdrive_job(db: Session, job: GDriveJob) -> None:
    """同 _notify_camera_job：推播失敗只記 log。"""
    try:
        schedule_job_notification(
            db, "gdrive", job.id, job.user_id,
            job.folder_name or f"Google Drive 匯入 #{job.id}",
            (job.status or "").lower(), None,
        )
    except Exception:
        logger.warning("gdrive job=%s: 完成通知排程失敗", job.id, exc_info=True)


async def sync_gdrive_job_with_spark(db: Session, job: GDriveJob) -> tuple[dict, str]:
    """向 Spark 查一次已送出的 GDrive 任務，終態寫回 DB 並推播。回傳 (Spark 原始回應, 本地狀態)。

    Spark 查不到／逾時就回空 dict，狀態沿用 DB 原值（不會把進行中的任務誤判成失敗）。
    任務頁輪詢與 services/job_notifier 的背景同步都走這裡。
    """
    spark: dict = {}
    if job.spark_job_id:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                sr = await client.get(
                    f"{SPARK_API_URL}/jobs/{job.spark_job_id}",
                    headers={"x-api-key": SPARK_API_KEY},
                )
            if sr.status_code == 200:
                spark = sr.json()
        except Exception:
            pass
    status = _gdrive_status_from_spark(spark, job)
    if status in ("completed", "failed") and job.status != status:
        def finish():
            job.status = status
            error = spark.get("error")
            if error:
                job.error_message = error
            job.completed_at = _spark_completed_at(spark)
            job.updated_at = datetime.utcnow()
            db.commit()
            _notify_gdrive_job(db, job)

        await run_in_threadpool(finish)

    return spark, status
