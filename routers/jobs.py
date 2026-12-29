"""/jobs：相機縮時任務的增刪查改與內部狀態回寫。"""
import json as _json
import logging
import os as _os
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from models import TimelapsJob, User
from schemas import UtcDatetime
from services import job_access, spark_jobs

router = APIRouter(prefix="/jobs", tags=["timelapse_jobs"])
logger = logging.getLogger(__name__)


class JobCreate(BaseModel):
    job_id: str
    camera_id: Optional[int] = None
    camera_name: Optional[str] = None
    serial_id: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    fps: Optional[int] = None
    resolution: Optional[str] = None
    # 送給相機端縮時端點的原始參數（長度、AI 選項、16:9 副本）。失敗後「重試」要照原樣再送一次，
    # 而 Spark 的狀態回應不帶這些，所以建立時存一份（2026-11-30，R-018）。
    params: Optional[dict] = None

class JobUpdate(BaseModel):
    status: Optional[str] = None
    percent_complete: Optional[int] = None
    # Spark 回報的產出影片實際長度（秒）。若前端轉態通知有帶就存，沒有就 None。
    video_duration_secs: Optional[float] = None

class JobResponse(BaseModel):
    id: int
    job_id: str
    camera_id: Optional[int]
    camera_name: Optional[str]
    serial_id: Optional[str]
    status: str
    percent_complete: int
    start_date: Optional[str]
    end_date: Optional[str]
    fps: Optional[int]
    resolution: Optional[str]
    created_at: UtcDatetime
    updated_at: UtcDatetime
    # 建立者（2026-10-14 起 symotus_admin 看得到所有人的任務，列表要能分辨是誰建的）。
    # 不是資料表欄位，由 _attach_owner_names() 在回應前掛上去。
    owner_id: Optional[int] = None
    owner_name: Optional[str] = None
    # 建立時送出的參數（給「重試」用）；2026-11-30 前建立的任務是 None。
    params: Optional[dict] = None

    @field_validator("params", mode="before")
    @classmethod
    def _params_from_text(cls, v):
        # 資料表存 JSON 字串；壞掉的內容當作沒有，不要讓整個列表 500。
        if v is None or isinstance(v, dict):
            return v
        try:
            parsed = _json.loads(v)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    class Config:
        from_attributes = True


@router.post("", response_model=JobResponse)
def create_job(
    body: JobCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # 如果已存在就更新，不重複建立
    existing = db.query(TimelapsJob).filter(TimelapsJob.job_id == body.job_id).first()
    if existing:
        return existing

    job = TimelapsJob(
        user_id=current_user.id,
        job_id=body.job_id,
        camera_id=body.camera_id,
        camera_name=body.camera_name,
        serial_id=body.serial_id,
        start_date=body.start_date,
        end_date=body.end_date,
        fps=body.fps,
        resolution=body.resolution,
        params=_json.dumps(body.params, ensure_ascii=False) if body.params else None,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


@router.get("", response_model=list[JobResponse])
async def list_jobs(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """列出相機縮時 jobs，並順手把未結束的 job 與 Spark 對齊。

    相機縮時的進度原本只有前端浮動卡片會回寫（TimelapsFloatingCard 輪詢 Spark
    後 PUT /jobs/{id}），使用者一關分頁就永遠定格——Spark 明明做完了，DB 還是
    processing/29%，也拿不到下載鈕。Spark 不會回呼 /jobs/internal（任務是相機
    後端提交的，callback_url 不指向本服務），所以在此比照 GET /jobs/gdrive/{id}
    的做法，於查詢時主動同步。Spark 查不到或逾時就沿用 DB 原值，不影響列表回應。
    """

    def load():
        jobs = job_access._scope_for_read(db.query(TimelapsJob), TimelapsJob, current_user).order_by(
            TimelapsJob.created_at.desc()).all()
        return jobs

    jobs = await run_in_threadpool(load)

    await spark_jobs._sync_jobs_with_spark(db, jobs)
    await run_in_threadpool(job_access._attach_owner_names, db, jobs)
    return jobs


@router.put("/{job_id}", response_model=JobResponse)
async def update_job(
    job_id: str,
    body: JobUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    def load():
        job = job_access._scope_to_user(
            db.query(TimelapsJob).filter(TimelapsJob.job_id == job_id),
            TimelapsJob, current_user,
        ).first()
        return job

    job = await run_in_threadpool(load)

    if not job:
        raise HTTPException(404, "Job 不存在")
    claimed = body.status.lower() if body.status is not None else None
    # 終態要向 Spark 查證（理由見下）；連外的部分先做完，再進執行緒改資料庫
    data = await spark_jobs._query_spark_job(job_id) if claimed in ("completed", "failed") else None

    def apply():
        # 重讀並鎖住：等 Spark 回應的這段時間，任務可能已被背景同步或另一個分頁改成終態
        job = db.query(TimelapsJob).filter(TimelapsJob.job_id == job_id).populate_existing().with_for_update().first()
        if not job:
            raise HTTPException(404, "Job 不存在")
        notify_after_commit = False
        # 晚到的進度（例如輪詢中的舊分頁）不能把已結束的任務改回處理中，整筆略過
        if body.status is None:
            stale = (job.status or "").lower() == "completed"
        else:
            stale = not spark_jobs.accepts_status(job.status, body.status)
        if stale:
            return job
        if body.status is not None:
            # 呼叫端可能送 "Completed"；spark_status 已被 _spark_status_to_local 正規化成
            # 小寫，兩邊要在同一個大小寫基準上比較，否則真實請求會被誤判成偽報。
            if claimed in ("completed", "failed"):
                # 終態會被計費採計金額，不能信任呼叫端自己宣稱的值（使用者可以直接
                # PUT {"status":"completed"} 讓任務被計費）。改向 Spark 查證，沿用
                # _sync_jobs_with_spark 同一套查詢／狀態對照，不要另寫一套。
                spark_status = spark_jobs._spark_status_to_local(data.get("status")) if data else None
                if spark_status is None:
                    # 查不到／逾時／回錯／_spark_status_to_local 回 None（未知狀態）
                    # 都算「無法查證」：不寫入無法查證的終態，等使用者之後打開任務
                    # 列表時 _sync_jobs_with_spark 會再處理一次。
                    logger.warning(
                        "job_id=%s: PUT 宣稱終態 status=%s，但 Spark 無法查證"
                        "（查不到/逾時/回錯/狀態未知），暫不改狀態",
                        job_id, claimed,
                    )
                elif spark_status != claimed:
                    # Spark 說法跟呼叫端宣稱的不一致，可能是偽報，留痕但不改狀態。
                    logger.warning(
                        "job_id=%s: PUT 宣稱 status=%s，但 Spark 回報 status=%s，"
                        "疑似偽報，暫不改狀態",
                        job_id, claimed, spark_status,
                    )
                else:
                    # Spark 確認一致：終態一律用 Spark 的權威值，忽略呼叫端送的
                    # completed_at／video_duration_secs。
                    # 只在「從非 completed 轉為 completed」時寫入 completed_at，
                    # 避免重複同步到同一結果時把完成日往後改，導致用量從舊日搬到新日。
                    transitioned = (job.status or "").lower() != spark_status
                    if spark_status == "completed" and (job.status or "").lower() != "completed":
                        job.completed_at = spark_jobs.parse_spark_completed_at(
                            data.get("completed_at"), datetime.utcnow())
                    job.status = spark_status
                    if transitioned:
                        notify_after_commit = True
                    # video_duration_secs 只在目前為 None 時才寫，讓後到的真值仍能
                    # 補上先到的 None；一旦有值就不再被（Spark 的）新值覆蓋。
                    spark_duration = data.get("video_duration_secs")
                    if job.video_duration_secs is None and spark_duration is not None:
                        job.video_duration_secs = spark_duration
                    # 失敗原因也要在這裡寫：前端看到失敗會先 PUT 成 failed，任務一進終態
                    # _sync_jobs_with_spark 就不再碰它，原因會永遠是空的。
                    if spark_status == "failed" and data.get("error"):
                        job.error_message = data.get("error")
            else:
                job.status = body.status
        if body.percent_complete is not None:
            job.percent_complete = body.percent_complete
        job.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(job)
        if notify_after_commit:
            spark_jobs._notify_camera_job(db, job)
        return job

    return await run_in_threadpool(apply)


@router.delete("/{job_id}")
def delete_job(
    job_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    job = job_access._scope_to_user(
        db.query(TimelapsJob).filter(TimelapsJob.job_id == job_id),
        TimelapsJob, current_user,
    ).first()
    if not job:
        raise HTTPException(404, "Job 不存在")
    db.delete(job)
    db.commit()
    return {"message": "已刪除"}


# ── Internal endpoint（Spark callback server-to-server）──────────────────
CAMERA_SERVICE_KEY = _os.environ.get("CAMERA_SERVICE_KEY", "")


class JobInternalUpdate(BaseModel):
    status: Optional[str] = None
    percent_complete: Optional[int] = None
    video_url: Optional[str] = None
    error_message: Optional[str] = None
    image_count: Optional[int] = None
    processing_time_secs: Optional[str] = None
    # Spark 回呼若帶上真正的完成時間就用它；這個 endpoint 實務上從未被 Spark
    # 呼叫過（Spark 不會 callback），但保留欄位以防萬一，行為與 list 同步一致。
    completed_at: Optional[str] = None
    # Spark 回報的產出影片實際長度（秒）。
    video_duration_secs: Optional[float] = None

@router.put("/internal/{job_id}")
def internal_update_job(
    job_id: str,
    body: JobInternalUpdate,
    request: "Request",
    db: Session = Depends(get_db),
):
    """server-to-server endpoint，不需要 user token，但要帶真正的服務金鑰（CAMERA_SERVICE_KEY）。

    舊版比對的是寫死在原始碼裡的固定字串，等於沒有驗證。金鑰未設定時一律拒絕（fail-closed）；
    edge nginx 也封鎖了這個路徑的對外存取。"""
    if not job_access._secret_matches(request.headers.get("x-service-key"), CAMERA_SERVICE_KEY):
        raise HTTPException(403, "Invalid service key")

    job = db.query(TimelapsJob).filter(TimelapsJob.job_id == job_id).with_for_update().first()
    if not job:
        return {"message": "Job not found, ignored"}
    if body.status is not None and not spark_jobs.accepts_status(job.status, body.status):
        return {"message": "Stale update, ignored"}   # 晚到或亂序的回報

    if body.status is not None:
        # 只在「從非 completed 轉為 completed」時寫入 completed_at，避免重複
        # 回呼同一結果時把完成日往後改，導致用量從舊日搬到新日。
        if body.status == "completed" and job.status != "completed":
            # 這個 endpoint 實務上從未被 Spark 呼叫過，但若真的帶上完成時間就
            # 優先採用（與 list 同步的邏輯一致），沒有才退回 utcnow()。
            job.completed_at = spark_jobs.parse_spark_completed_at(body.completed_at, datetime.utcnow())
        job.status = body.status
    # 同上（見 update_job）：video_duration_secs 用「目前為 None 且傳入非 None」
    # 判斷，不綁轉態守衛，讓後到的真值仍能補上先到的 None；completed_at 語意不變。
    if job.video_duration_secs is None and body.video_duration_secs is not None:
        job.video_duration_secs = body.video_duration_secs
    if body.percent_complete is not None: job.percent_complete = body.percent_complete
    if body.video_url is not None: job.video_url = body.video_url
    if body.error_message is not None: job.error_message = body.error_message
    if body.image_count is not None: job.image_count = body.image_count
    if body.processing_time_secs is not None: job.processing_time_secs = str(body.processing_time_secs)
    job.updated_at = datetime.utcnow()
    db.commit()
    return {"message": "Updated"}
