"""/jobs/gdrive：Google Drive 授權與匯入任務的端點。"""
import json
import logging
import re
import secrets
from datetime import datetime
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from auth import (
    create_gdrive_oauth_ticket, create_video_ticket, decode_gdrive_callback_ticket,
    decode_gdrive_oauth_ticket, decode_video_ticket, get_current_user,
)
from config import settings
from database import get_db
from models import GDriveJob, User
from schemas import utc_iso
from services import gdrive_pipeline, google_oauth, job_access, spark_jobs

router = APIRouter(prefix="/jobs", tags=["timelapse_jobs"])
logger = logging.getLogger(__name__)


class FileRef(BaseModel):
    id: str
    name: Optional[str] = None


GDRIVE_STATE_COOKIE = "gdrive_oauth_state"


@router.get("/gdrive/oauth/url")
def gdrive_oauth_url(
    response: Response,
    current_user: User = Depends(get_current_user),
):
    """回傳 Google 同意畫面網址，前端直接整頁導向過去（不開彈窗）。

    state 同時做兩件事：夾帶簽章 ticket 讓 callback 認得使用者，
    以及寫進 HttpOnly cookie 供 callback 做 round-trip 比對防 CSRF。
    """
    if not (settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET):
        raise HTTPException(500, "伺服器未設定 Google OAuth 憑證（GOOGLE_CLIENT_ID/SECRET）")

    state = create_gdrive_oauth_ticket(current_user.id)
    response.set_cookie(GDRIVE_STATE_COOKIE, state, max_age=600,
                        httponly=True, secure=True, samesite="lax", path="/")
    params = urlencode({
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": settings.GDRIVE_REDIRECT_URI,
        "response_type": "code",
        "scope": google_oauth.DRIVE_SCOPE,
        "access_type": "offline",
        "prompt": "consent",   # 強制同意，確保每次都拿得到 refresh_token
        "state": state,
    })
    return {"auth_url": f"{google_oauth.GOOGLE_AUTH_URL}?{params}"}


@router.get("/gdrive/oauth/callback")
async def gdrive_oauth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    """Google 授權完成後導回這裡（top-level GET，沒有 Authorization header）。

    身分來自 state 裡的簽章 ticket；防 CSRF 靠 state 與 cookie 的 round-trip 比對。
    無論成敗都清掉 cookie，並 307 回前端 /gdrive 帶上結果。
    """
    frontend = settings.FRONTEND_URL

    def _redirect(query: str) -> RedirectResponse:
        resp = RedirectResponse(f"{frontend}/gdrive?{query}")
        resp.delete_cookie(GDRIVE_STATE_COOKIE, path="/",
                           httponly=True, secure=True, samesite="lax")
        return resp

    if error:
        # 使用者在同意畫面按取消：不是錯誤，靜默返回
        return _redirect("gdrive=cancelled")

    saved_state = request.cookies.get(GDRIVE_STATE_COOKIE)
    try:
        state_ok = bool(state) and bool(saved_state) and secrets.compare_digest(state, saved_state)
    except (TypeError, ValueError):
        # compare_digest 只接受 ASCII str/bytes；非 ASCII 的 state 視同不符
        state_ok = False
    if not state_ok:
        return _redirect("gdrive=error&reason=state")

    user_id = decode_gdrive_oauth_ticket(state)
    if not user_id:
        return _redirect("gdrive=error&reason=state")

    try:
        td = await google_oauth._exchange_auth_code(code, settings.GDRIVE_REDIRECT_URI)
    except (HTTPException, httpx.HTTPError, ValueError):
        logger.warning("GDrive redirect 授權碼交換失敗", exc_info=True)
        return _redirect("gdrive=error&reason=exchange")

    if not isinstance(td, dict):
        logger.warning("GDrive redirect 授權碼交換回傳非預期格式（%r）", type(td))
        return _redirect("gdrive=error&reason=exchange")

    refresh_token = td.get("refresh_token")
    access_token = td.get("access_token")
    if not refresh_token:
        # 帶了 prompt=consent 仍拿不到，代表無法長期綁定，直接視為失敗
        logger.warning("GDrive redirect 授權未取得 refresh_token（user_id=%s）", user_id)
        return _redirect("gdrive=error&reason=no_refresh_token")

    email = await google_oauth._fetch_google_email(access_token) if access_token else None
    try:
        await run_in_threadpool(google_oauth._upsert_drive_credential,
                                db, user_id, refresh_token, email, td.get("scope"))
    except Exception:
        logger.warning("GDrive 憑證寫入失敗（user_id=%s）", user_id, exc_info=True)
        await run_in_threadpool(db.rollback)
        return _redirect("gdrive=error&reason=store")
    return _redirect("gdrive=connected")


def _video_download_url(job: GDriveJob) -> Optional[str]:
    """產生不含祕鑰的影片下載連結。

    絕對不要把 Spark 的 URL 直接交給瀏覽器：那個連結長成
    `.../download?api_key=<SPARK_API_KEY>`，等於把 Spark 的完整 API 權限
    交出去（分享連結、瀏覽器紀錄、Referer 都會外流）。改成指向本服務的代理
    端點，由後端持 key 去取檔，前端只拿到一張綁 user+job 的短效 ticket。
    """
    if not job.spark_job_id:
        return None
    ticket = create_video_ticket(job.user_id, job.id)
    return f"{settings.PUBLIC_BASE_URL}/jobs/gdrive/{job.id}/video?t={ticket}"


@router.get("/gdrive/{job_id}/video")
async def download_gdrive_video(job_id: int, t: str, request: Request, db: Session = Depends(get_db)):
    """代理下載已生成的影片，避免把 SPARK_API_KEY 曝露給瀏覽器。

    身分靠 query string 的短效 ticket——瀏覽器的 top-level 下載導覽帶不了
    Authorization header。ticket 同時綁定 user 與 job，所以不能拿別人的 ticket
    換這支影片，也不能拿這支的 ticket 換別支。

    支援分段讀取：Range／If-Range 原樣轉給 Spark（它用 FileResponse 直接送檔），
    206／416 與 Content-Range 原樣轉回，<video> 才能邊下載邊播、拖曳進度。
    """
    claims = decode_video_ticket(t)
    if not claims:
        raise HTTPException(403, "下載連結已過期，請重新整理頁面")
    user_id, ticket_job_id = claims
    if ticket_job_id != job_id:
        raise HTTPException(403, "下載連結與此任務不符")

    def load():
        job = db.query(GDriveJob).filter(
            GDriveJob.id == job_id,
            GDriveJob.user_id == user_id,
        ).first()
        if not job or not job.spark_job_id:
            raise HTTPException(404, "找不到此任務的影片")
        spark_job_id = job.spark_job_id
        db.close()   # 下載可能很久，期間不佔用資料庫連線
        return spark_job_id

    spark_job_id = await run_in_threadpool(load)

    return await spark_jobs._stream_spark_video(spark_job_id, request, f"timelapse_{job_id}.mp4")


@router.get("/gdrive/oauth/status")
def gdrive_oauth_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """前端進 /gdrive 時先問這支，決定要顯示「連接」還是直接開 Picker。"""
    cred = google_oauth._get_drive_credential(db, current_user.id)
    return {"connected": bool(cred), "google_email": cred.google_email if cred else None}


@router.post("/gdrive/oauth/token")
async def gdrive_picker_token(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """代發一份短效 access token 給 Google Picker 用。

    前端因此不必自己跑 OAuth（那會開彈窗），只需要這一次 API 呼叫。
    """
    cred = await run_in_threadpool(google_oauth._get_drive_credential, db, current_user.id)
    if not cred:
        raise HTTPException(404, "尚未連接 Google Drive")
    try:
        td = await google_oauth._refresh_access_token(cred.refresh_token)
    except google_oauth.TransientGoogleError:
        logger.warning("GDrive refresh 暫時無法處理（user_id=%s）", current_user.id, exc_info=True)
        raise HTTPException(503, "暫時無法連上 Google，請稍後再試")
    except RuntimeError:
        logger.warning("GDrive refresh token 失效（user_id=%s）", current_user.id, exc_info=True)
        raise HTTPException(409, "Google 授權已失效，請重新連接 Google Drive")
    except httpx.HTTPError:
        logger.warning("GDrive refresh 暫時無法連上 Google（user_id=%s）", current_user.id, exc_info=True)
        raise HTTPException(503, "暫時無法連上 Google，請稍後再試")
    return {"access_token": td.get("access_token"), "expires_in": td.get("expires_in", 0)}


@router.delete("/gdrive/oauth")
async def gdrive_oauth_disconnect(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """解除連接：向 Google 撤銷並刪掉本地憑證。未連接時視為已完成。"""
    cred = await run_in_threadpool(google_oauth._get_drive_credential, db, current_user.id)
    if not cred:
        return {"revoked": False}
    await google_oauth._revoke_google_token(cred.refresh_token)

    def remove():
        db.delete(cred)
        db.commit()

    await run_in_threadpool(remove)

    return {"revoked": True}


_HHMM = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class VideoStyleFields(BaseModel):
    daily_pick_times: Optional[list[str]] = Field(None, min_length=1, max_length=24)
    daily_pick_every_days: Optional[int] = Field(None, ge=1, le=90)
    daily_pick_window_min: Optional[int] = Field(None, ge=1, le=720)
    deflicker_window: Optional[int] = Field(None, ge=3, le=101)
    dissolve_hold_sec: Optional[float] = Field(None, gt=0, le=30)
    dissolve_fade_sec: Optional[float] = Field(None, ge=0, le=30)

    @field_validator("daily_pick_times")
    @classmethod
    def _check_times(cls, v):
        if v is not None:
            bad = [t for t in v if not _HHMM.match(t)]
            if bad:
                raise ValueError(f"daily_pick_times 需為 HH:MM：{bad}")
        return v


class GDriveJobRequest(VideoStyleFields):
    folder_id: Optional[str] = None          # 向後相容：單一資料夾
    folder_name: Optional[str] = None
    folder_ids: Optional[list[str]] = None   # 多選：資料夾（後端列出內含照片）
    files: Optional[list[FileRef]] = None    # 多選：個別照片
    selection_name: Optional[str] = None     # 顯示用（如「2 個資料夾、30 張照片」）
    auth_code: Optional[str] = None   # 舊 popup 流程才會帶；redirect 流程改用綁定憑證
    fps: int = 30
    resolution: Optional[str] = "1920x1080"
    rain_fog_detection: bool = False
    darkness_detection: bool = False
    image_recovery: bool = False
    stabilization: bool = False
    max_images: Optional[int] = None
    duration_seconds: Optional[int] = None


@router.post("/gdrive")
async def create_gdrive_job(
    body: GDriveJobRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """從 Google Drive 建立縮時影片 job（OAuth + Picker 流程，支援多選）。

    有兩條取得 token 的路徑，皆用消費者自己的權限並發下載 Picker 選到的「照片與/或
    資料夾」→ NAS（/homes/firmness/gdrive_<id>）→ 呼叫 Spark POST /jobs/nas，不再爬
    公開連結：

    - 正常路徑（整頁 redirect）：用戶已透過 `/gdrive/oauth/url` 完成整頁授權並綁定
      `GoogleDriveCredential`，本次呼叫直接用該長期 refresh token 換一份新的 access
      token（`_refresh_access_token`）。refresh 失敗依錯誤型別分類：`RuntimeError`
      （token 失效）回 409 請用戶重新連接；`httpx.HTTPError`（Google 暫時不可連）回
      503；其餘例外視為真的伺服器錯誤，原樣往外拋成 500。
    - 舊路徑（`auth_code`，GIS popup 相容）：舊前端仍會在請求帶上 GIS code client
      取得的 offline 授權碼，後端當場用 `redirect_uri='postmessage'` 換 refresh +
      access token。僅為 auth-service 與前端分階段部署期間保留的相容分支，前端全面
      改用綁定憑證後可移除。
    """
    # 疊化會把每張照片拉成「停留＋淡化」秒，跟「指定影片長度」互斥（Spark 同樣規則回 422）。
    # 疊化影片的長度請用 daily_pick_every_days 控制。
    if body.dissolve_hold_sec is not None and body.duration_seconds:
        raise HTTPException(422, "疊化不能和指定影片長度一起使用，請改用「每幾天取一天」控制長度")
    folder_ids = list(body.folder_ids or [])
    if body.folder_id:
        folder_ids.append(body.folder_id)
    picked_files = [{"id": f.id, "name": f.name} for f in (body.files or []) if f.id]
    if not folder_ids and not picked_files:
        raise HTTPException(400, "未選取任何資料夾或照片")
    if not (settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET):
        raise HTTPException(500, "伺服器未設定 Google OAuth 憑證（GOOGLE_CLIENT_ID/SECRET）")

    if body.auth_code:
        # 舊路徑（GIS popup）：授權碼當場換 token，以 redirect_uri='postmessage' 交換
        td = await google_oauth._exchange_auth_code(body.auth_code)
        access_token = td.get("access_token")
        refresh_token = td.get("refresh_token")
        expires_in = td.get("expires_in", 0)
        if not access_token:
            raise HTTPException(400, "Google 授權交換未取得 access token")
        if not refresh_token:
            # 用戶若先前已授權，Google 可能不再回 refresh token；短任務用 access token 仍可完成，
            # 但超過 token 壽命的長任務無法續期。
            logger.warning("GDrive auth_code 交換未取得 refresh_token（用戶可能已授權過）")
    else:
        # 新路徑（整頁 redirect）：用長期綁定的憑證換一份 access token
        cred = await run_in_threadpool(google_oauth._get_drive_credential, db, current_user.id)
        if not cred:
            raise HTTPException(400, "尚未連接 Google Drive，請先完成授權")
        refresh_token = cred.refresh_token
        try:
            td = await google_oauth._refresh_access_token(refresh_token)
        except google_oauth.TransientGoogleError:
            logger.warning("GDrive refresh 暫時無法處理（user_id=%s）", current_user.id, exc_info=True)
            raise HTTPException(503, "暫時無法連上 Google，請稍後再試")
        except RuntimeError:
            logger.warning("GDrive refresh token 失效（user_id=%s）", current_user.id, exc_info=True)
            raise HTTPException(409, "Google 授權已失效，請重新連接 Google Drive")
        except httpx.HTTPError:
            logger.warning("GDrive refresh 暫時無法連上 Google（user_id=%s）", current_user.id, exc_info=True)
            raise HTTPException(503, "暫時無法連上 Google，請稍後再試")
        access_token = td.get("access_token")
        expires_in = td.get("expires_in", 0)
        if not access_token:
            raise HTTPException(400, "Google 授權交換未取得 access token")

    # 續傳所需的完整參數：folder_ids / picked_files / AI 選項都只存在於這次請求裡，
    # 不落地的話重啟後就無法重建下載清單，續傳也就無從談起。
    params = {
        "folder_ids": folder_ids,
        "picked_files": picked_files,
        "fps": body.fps,
        "resolution": body.resolution,
        "rain_fog_detection": body.rain_fog_detection,
        "darkness_detection": body.darkness_detection,
        "image_recovery": body.image_recovery,
        "stabilization": body.stabilization,
        "max_images": body.max_images,
        "duration_seconds": body.duration_seconds,
        **gdrive_pipeline._style_payload(body.model_dump()),
    }

    def create():
        job = GDriveJob(
            user_id=current_user.id,
            folder_id=(folder_ids[0] if folder_ids else None),
            folder_name=body.selection_name or body.folder_name,
            google_refresh_token=refresh_token,
            status="pending", fps=body.fps, resolution=body.resolution,
            job_params=json.dumps(params, ensure_ascii=False),
        )
        db.add(job); db.commit(); db.refresh(job)
        return job

    job = await run_in_threadpool(create)

    gdrive_pipeline._launch_gdrive_pipeline(
        job.id,
        folder_ids=folder_ids, picked_files=picked_files, refresh_token=refresh_token,
        body_fps=body.fps, body_resolution=body.resolution,
        rain_fog=body.rain_fog_detection, darkness=body.darkness_detection,
        max_images=body.max_images,
        initial_access_token=access_token, initial_expires_in=expires_in,
        duration_seconds=body.duration_seconds, image_recovery=body.image_recovery,
        stabilization=body.stabilization, style=gdrive_pipeline._style_payload(body.model_dump()),
    )
    return {"job_id": job.id, "status": "pending", "message": "已開始：用你的 Google 權限下載照片 → Spark 生成"}


class GDriveResumeRequest(VideoStyleFields):
    """續傳時可覆寫的設定（未給的沿用原本的 job_params）。

    只開放不會讓「已下載的照片作廢」的欄位：AI 選項、影片時長與影片風格都只影響送 Spark
    之後的處理。resolution / fps 刻意不開放——照片是依當初的解析度抓對應尺寸的
    縮圖，事後改成 4K 只會拿到不足尺寸的素材。
    """
    rain_fog_detection: Optional[bool] = None
    darkness_detection: Optional[bool] = None
    image_recovery: Optional[bool] = None
    stabilization: Optional[bool] = None
    duration_seconds: Optional[int] = None


@router.post("/gdrive/{job_id}/resume")
async def resume_gdrive_job(
    job_id: int,
    body: Optional[GDriveResumeRequest] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """續傳一個被中斷的 Google Drive 任務，可順便改設定。

    NAS 上已下載的照片會全部保留並跳過，只補齊缺的部分；若上次已完成下載與抽樣，
    這裡等於只是重新送一次 Spark。需要 job_params（新版建立的任務才有）。

    可覆寫設定的用途：Spark 端因設定而失敗時（例如 job 42 的 quality gate 把
    整批照片刷光導致 worker 死鎖），沒有覆寫就只能原封重送、必然再失敗一次，
    否則得重新下載數 GB。
    """

    def load():
        job = job_access._scope_to_user(
            db.query(GDriveJob).filter(GDriveJob.id == job_id),
            GDriveJob, current_user,
        ).first()
        return job

    job = await run_in_threadpool(load)

    if not job:
        raise HTTPException(404, "找不到此任務")
    if job_id in gdrive_pipeline._RUNNING_GDRIVE_TASKS:
        return {"job_id": job.id, "status": job.status, "message": "此任務正在執行中"}
    if (job.status or "") not in ("interrupted", "failed"):
        raise HTTPException(409, f"目前狀態（{job.status}）不需要續傳")
    if not job.job_params:
        raise HTTPException(
            409, "此任務是舊版建立的，沒有保存續傳所需的選取清單，請重新建立任務")
    try:
        params = json.loads(job.job_params)
    except Exception:
        raise HTTPException(500, "續傳參數毀損，請重新建立任務")

    refresh_token = job.google_refresh_token
    if not refresh_token:
        cred = await run_in_threadpool(google_oauth._get_drive_credential, db, current_user.id)
        if not cred:
            raise HTTPException(400, "尚未連接 Google Drive，請先完成授權")
        refresh_token = cred.refresh_token
    try:
        td = await google_oauth._refresh_access_token(refresh_token)
    except google_oauth.TransientGoogleError:
        raise HTTPException(503, "暫時無法連上 Google，請稍後再試")
    except RuntimeError:
        raise HTTPException(409, "Google 授權已失效，請重新連接 Google Drive")
    except httpx.HTTPError:
        raise HTTPException(503, "暫時無法連上 Google，請稍後再試")

    # 套用覆寫並寫回 job_params：之後若再被中斷，續傳要沿用新設定而不是退回舊的
    overrides = body.model_dump(exclude_none=True) if body else {}
    if overrides:
        params.update(overrides)
    if params.get("dissolve_hold_sec") is not None and params.get("duration_seconds"):
        raise HTTPException(422, "疊化不能和指定影片長度一起使用，請改用「每幾天取一天」控制長度")

    def save() -> bool:
        # 以條件式更新「搶下」這次續傳：連點時只有一個請求能啟動下載
        changes = {"status": "pending", "error_message": None}
        if overrides:
            changes["job_params"] = json.dumps(params, ensure_ascii=False)
        claimed = db.query(GDriveJob).filter(
            GDriveJob.id == job_id, GDriveJob.status.in_(("interrupted", "failed")),
        ).update(changes, synchronize_session=False)
        db.commit()
        if claimed == 1 and overrides:
            logger.info("gdrive job %s 續傳並覆寫設定：%s", job_id, overrides)
        db.refresh(job)
        return claimed == 1

    if not await run_in_threadpool(save):
        return {"job_id": job.id, "status": job.status, "message": "此任務正在執行中"}

    gdrive_pipeline._launch_gdrive_pipeline(
        job.id,
        folder_ids=params.get("folder_ids") or [],
        picked_files=params.get("picked_files") or [],
        refresh_token=refresh_token,
        body_fps=params.get("fps") or job.fps or 30,
        body_resolution=params.get("resolution") or job.resolution,
        rain_fog=bool(params.get("rain_fog_detection")),
        darkness=bool(params.get("darkness_detection")),
        max_images=params.get("max_images"),
        initial_access_token=td.get("access_token"),
        initial_expires_in=td.get("expires_in", 0),
        duration_seconds=params.get("duration_seconds"),
        image_recovery=bool(params.get("image_recovery")),
        stabilization=bool(params.get("stabilization")),
        style=gdrive_pipeline._style_payload(params),
    )
    msg = "已續傳：跳過已下載的照片，只補齊缺的部分"
    if overrides:
        msg += f"（已套用新設定：{', '.join(overrides)}）"
    return {"job_id": job.id, "status": "pending", "message": msg, "applied_overrides": overrides}


@router.get("/gdrive")
def list_gdrive_jobs(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列出 Google Drive 縮時 jobs：一般用戶看自己的，symotus_admin／jobs_view_all 看全部"""
    jobs = job_access._scope_for_read(db.query(GDriveJob), GDriveJob, current_user).order_by(
        GDriveJob.created_at.desc()).all()
    names = job_access._owner_names(db, {j.user_id for j in jobs})
    return [
        {
            "job_id": job.id,
            "owner_id": job.user_id,
            "owner_name": names.get(job.user_id),
            "status": job.status,
            "folder_url": job.folder_url,
            "folder_name": job.folder_name,
            "fps": job.fps,
            "resolution": job.resolution,
            "total_images": job.total_images,
            "downloaded_count": job.downloaded_count,
            "video_download_url": _video_download_url(job),
            "error_message": job.error_message,
            "resumable": job.status in ("interrupted", "failed") and bool(job.job_params),
            "created_at": utc_iso(job.created_at),
            "downloaded_at": utc_iso(job.downloaded_at),
            "completed_at": utc_iso(job.completed_at),
        }
        for job in jobs
    ]

@router.get("/gdrive/{job_id}")
async def get_gdrive_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查詢 Google Drive 縮時 job 進度。

    送 Spark 前（pending/listing/downloading/submitted）回本地 GDriveJob 進度；
    一旦有 spark_job_id 就直接輪詢 Spark GET /jobs/{id} 取即時狀態（不再 proxy Camera Backend）。
    """

    def load():
        job = job_access._scope_for_read(
            db.query(GDriveJob).filter(GDriveJob.id == job_id),
            GDriveJob, current_user,
        ).first()
        return job

    job = await run_in_threadpool(load)

    if not job:
        raise HTTPException(404, "找不到此任務")

    total = job.total_images or 0
    downloaded = job.downloaded_count or 0

    # 階段一：尚未送 Spark → 回本地下載進度
    if not job.spark_job_id:
        local_percent = {"pending": 2, "listing": 5, "downloading": 0, "submitted": 60,
                         "failed": 0, "interrupted": 0}
        percent = local_percent.get(job.status, 2)
        if job.status in ("downloading", "interrupted") and total > 0:
            percent = max(5, int(downloaded / total * 55))  # 下載階段佔 5~60%
        stage_map = {
            "pending": "準備中",
            "listing": "讀取 Google Drive 資料夾中",
            "downloading": f"下載照片中（{downloaded}/{total}）",
            "submitted": "送出 Spark 生成中",
            "failed": "失敗",
            "interrupted": f"已中斷（{downloaded}/{total}），可續傳",
        }
        return {
            "job_id": job.id,
            "status": job.status,
            "percent_complete": percent,
            "image_count": total,
            "downloaded_count": downloaded,
            "current_stage": stage_map.get(job.status, "處理中"),
            "video_download_url": _video_download_url(job),
            "error_message": job.error_message,
            # 前端據此顯示「繼續下載」；舊任務沒有 job_params 無法續傳
            "resumable": job.status in ("interrupted", "failed") and bool(job.job_params),
            "downloaded_at": utc_iso(job.downloaded_at),
            "completed_at": utc_iso(job.completed_at),
        }

    # 階段二：已送 Spark → 直接問 Spark（同步終態與推播也在 helper 裡，背景同步共用）
    spark, status = await spark_jobs.sync_gdrive_job_with_spark(db, job)

    percent = spark.get("percent_complete")
    if percent is None:
        percent = 100 if status == "completed" else (0 if status == "failed" else 70)
    image_count = spark.get("image_count") or total
    error = spark.get("error") or job.error_message

    video_url = _video_download_url(job) if status == "completed" else None

    # current_stage 是要顯示給使用者的中文標籤，所以用我們自己的——Spark 的
    # current_stage 是它的內部英文狀態（實測就是 "processing"），採用它會讓中文
    # 介面冒出英文字，而且資訊量還不如我們自己的標籤。
    stage_label = {"completed": "完成", "failed": "失敗"}.get(status, "生成中")
    # Spark 的細節與 ETA 才是使用者真正想知道的（"Batch 7/50 ...", "3h 27m"），
    # 原本整個被丟掉，畫面上只剩一個百分比，看起來就像卡住。
    return {
        "job_id": job.id,
        "status": status,
        "percent_complete": percent,
        "image_count": image_count,
        "downloaded_count": downloaded,
        "current_stage": stage_label,
        "stage_detail": spark.get("stage_detail") or None,
        "estimated_time_remaining": spark.get("estimated_time_remaining") or None,
        "spark_status": spark.get("status") or None,
        # 診斷用：spark_job_id 原本只存在 DB，任何 API 都不吐，導致「任務看似卡住」時
        # 沒有任何辦法從外部直接去問 Spark。spark_stage 是 Spark 自己的階段字串（被上面
        # 的中文標籤蓋掉了），quality_report 則原本整個被丟棄——品質關卡重跑時只有它看得出來。
        "spark_job_id": job.spark_job_id or None,
        "spark_stage": spark.get("current_stage") or None,
        "quality_report": spark.get("quality_report") or None,
        "video_download_url": video_url,
        "error_message": error,
        "downloaded_at": utc_iso(job.downloaded_at),
        "completed_at": utc_iso(job.completed_at),
    }


class SparkCallback(BaseModel):
    status: Optional[str] = None
    error: Optional[str] = None
    error_message: Optional[str] = None
    video_url: Optional[str] = None
    percent_complete: Optional[int] = None


@router.post("/gdrive/callback/{job_id}")
def gdrive_spark_callback(
    job_id: int,
    body: SparkCallback,
    request: Request,
    t: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Spark 完成後的 server-to-server 回呼（不需 user token）。
    狀態主要仍由 get_gdrive_job 與背景同步輪詢取得，此回呼為即時補強。

    驗證二擇一：送件時放進 callback_url 的簽章 ticket（綁定這一筆任務），或正確的 x-api-key。
    兩者都沒有就拒絕——任務編號是連號，舊版沒帶金鑰也放行，任何人都能改別人的任務狀態。
    部署當下已送出的任務，網址裡沒有 ticket 會被拒，由輪詢補上，不影響結果。
    """
    if not (decode_gdrive_callback_ticket(t or "") == job_id
            or job_access._secret_matches(request.headers.get("x-api-key"), spark_jobs.SPARK_API_KEY)):
        raise HTTPException(403, "Invalid callback credentials")

    job = db.query(GDriveJob).filter(GDriveJob.id == job_id).with_for_update().first()
    if not job:
        return {"message": "job not found, ignored"}
    if body.status and not spark_jobs.accepts_status(job.status, body.status):
        return {"message": "stale status, ignored"}   # 晚到或亂序的回報

    transitioned = False
    if body.status:
        transitioned = (job.status or "").lower() != body.status.lower()
        job.status = body.status
    err = body.error or body.error_message
    if err:
        job.error_message = err
    if transitioned and (body.status or "").lower() in ("completed", "failed"):
        job.completed_at = datetime.utcnow()
    if body.status == "completed":
        if job.spark_job_id:
            job.video_url = None      # 連結改為查詢時即時產生（見 _video_download_url）
        elif body.video_url:
            job.video_url = body.video_url
    db.commit()
    if transitioned:
        spark_jobs._notify_gdrive_job(db, job)
    return {"message": "ok"}


@router.delete("/gdrive/{job_id}")
async def delete_gdrive_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """刪除 Google Drive 縮時 job"""

    def load():
        job = job_access._scope_to_user(
            db.query(GDriveJob).filter(GDriveJob.id == job_id),
            GDriveJob, current_user,
        ).first()
        return job

    job = await run_in_threadpool(load)

    if not job:
        raise HTTPException(404, "找不到此任務")

    # 如果 Spark 有 job，也刪掉
    if job.spark_job_id:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.delete(
                    f"{spark_jobs.SPARK_API_URL}/jobs/{job.spark_job_id}",
                    headers={"x-api-key": spark_jobs.SPARK_API_KEY},
                )
        except Exception:
            pass

    def remove():
        db.delete(job)
        db.commit()

    await run_in_threadpool(remove)

    return {"message": "已刪除"}
