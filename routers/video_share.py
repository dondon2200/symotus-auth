"""/jobs/share、/jobs/public：縮時影片的公開分享連結。"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy.orm import Session

from auth import create_video_share_ticket, decode_video_share_ticket, get_current_user
from config import settings
from database import get_db
from models import GDriveJob, TimelapsJob, User
from permissions.gate import require_perm
from schemas import utc_iso
from services import job_access, spark_jobs

router = APIRouter(prefix="/jobs", tags=["timelapse_jobs"])

# ── 公開分享縮時影片 ──────────────────────────────────────────────────────────
# 任務頁的「分享影片」：登入者對自己（或 admin 對任何人）的已完成任務簽一張到期 ticket，
# 連結指向前端 /video/{token}；該頁再用同一 token 向這裡拿中繼資料與影片串流，全程不需登入。

class VideoShareRequest(BaseModel):
    kind: str                      # "camera" | "gdrive"
    job_id: str                    # 相機任務＝Spark job_id；GDrive＝本地 id
    days: Optional[int] = None     # 有效天數，預設 settings.VIDEO_SHARE_DEFAULT_DAYS


def _resolve_shareable_job(db: Session, kind: str, job_key: str):
    """回傳 (spark_job_id, 標題, 任務物件)；任務不存在或沒影片回 None。不做授權，呼叫端負責。"""
    if kind == "camera":
        job = db.query(TimelapsJob).filter(TimelapsJob.job_id == job_key).first()
        if not job or (job.status or "").lower() != "completed":
            return None
        return job.job_id, (job.camera_name or job.serial_id or job.job_id), job
    if kind == "gdrive":
        try:
            pk = int(job_key)
        except (TypeError, ValueError):
            return None
        job = db.query(GDriveJob).filter(GDriveJob.id == pk).first()
        if not job or (job.status or "").lower() != "completed" or not job.spark_job_id:
            return None
        return job.spark_job_id, (job.folder_name or f"Google Drive 匯入 #{job.id}"), job
    return None


@router.post("/share")
def create_video_share(
    body: VideoShareRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if body.kind not in ("camera", "gdrive"):
        raise HTTPException(422, "kind 必須是 camera 或 gdrive")
    days = body.days or settings.VIDEO_SHARE_DEFAULT_DAYS
    if not (1 <= days <= settings.VIDEO_SHARE_MAX_DAYS):
        raise HTTPException(422, f"有效天數需在 1～{settings.VIDEO_SHARE_MAX_DAYS} 天之間")
    found = _resolve_shareable_job(db, body.kind, body.job_id)
    if not found:
        raise HTTPException(404, "找不到可分享的影片（任務不存在或尚未完成）")
    _, title, job = found
    camera_id = getattr(job, "camera_id", None)
    if camera_id is not None:
        require_perm(db, current_user, "link", camera_id)
    elif not job_access._can_read_job(current_user, db, job):
        # Google Drive 任務沒有相機，看能不能讀這個任務
        raise HTTPException(404, "找不到可分享的影片（任務不存在或尚未完成）")
    token, exp = create_video_share_ticket(body.kind, body.job_id, days)
    return {
        "url": f"{settings.FRONTEND_URL}/video/{token}",
        "title": title,
        "expires_at": utc_iso(exp),
        "days": days,
    }


def _load_shared(db: Session, token: str):
    claims = decode_video_share_ticket(token)
    if not claims:
        raise HTTPException(404, "分享連結無效或已過期")
    kind, job_key, exp = claims
    found = _resolve_shareable_job(db, kind, job_key)
    if not found:
        raise HTTPException(404, "這部影片已不存在")
    spark_job_id, title, job = found
    return kind, spark_job_id, title, job, exp


@router.get("/public/{token}")
def get_shared_video_meta(token: str, db: Session = Depends(get_db)):
    kind, _, title, job, exp = _load_shared(db, token)
    base = f"{settings.PUBLIC_BASE_URL}/jobs/public/{token}/video"
    completed_at = getattr(job, "completed_at", None)
    return {
        "kind": kind,
        "title": title,
        "created_at": utc_iso(job.created_at),
        "completed_at": utc_iso(completed_at) if completed_at else None,
        "fps": job.fps,
        "resolution": job.resolution,
        "video_duration_secs": getattr(job, "video_duration_secs", None),
        "image_count": getattr(job, "image_count", None) or getattr(job, "total_images", None),
        "start_date": getattr(job, "start_date", None),
        "end_date": getattr(job, "end_date", None),
        "expires_at": utc_iso(exp),
        "video_url": base,
        "download_url": f"{base}?download=1",
    }


@router.get("/public/{token}/video")
async def stream_shared_video(token: str, request: Request, download: int = 0,
                              db: Session = Depends(get_db)):
    def load():
        kind, spark_job_id, _title, job, _ = _load_shared(db, token)
        key = job.job_id if kind == "camera" else job.id
        db.close()   # 播放可能很久，期間不佔用資料庫連線
        return spark_job_id, key

    spark_job_id, key = await run_in_threadpool(load)
    return await spark_jobs._stream_spark_video(spark_job_id, request, f"timelapse_{key}.mp4",
                                     inline=not download)
