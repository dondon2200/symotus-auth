from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import logging, asyncio

from config import settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_JOB_SYNC_TASK = None  # 縮時任務背景同步（services/job_notifier），同樣要持強引用
_NOTIFIER_TASK = None  # 相機開機通知，同樣要持強引用
_SERVICE_HOLD_TASK = None  # 停拍／恢復補送，同樣要持強引用
_BILLING_TASK = None  # 模組層級，避免 asyncio.create_task 的回傳值被 GC 回收後任務無聲消失

app = FastAPI(
    title="Symotus Auth Service",
    description="權限管理服務",
    version="1.0.0",
    # 新版 FastAPI 預設拒收沒帶 application/json 標頭的 JSON body；server-to-server 回呼
    # （Spark）的標頭不在我們控制內，維持升級前的寬鬆行為。
    strict_content_type=False,
)

# F-8：CORS 收斂為已知前端來源（前端與 /auth-api 同源，正常流量不依賴 CORS）
_ALLOWED_ORIGINS = list({
    settings.FRONTEND_URL,
    "https://user.symotus.com",
    "https://admin.symotus.com",
})

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
async def startup():
    """等 DB 準備好 → 升級 schema → 種子資料 → 背景工作。

    schema 只由 Alembic 維護（schema_migrations/），這裡不要再加 create_all 或 ALTER。
    升級失敗會讓服務起不來，這是刻意的：見 services/schema.py。
    """
    from services.schema import upgrade_to_head, wait_for_db
    wait_for_db()
    upgrade_to_head()
    logger.info("DB connected and schema is up to date")

    # 種子功能權限政策（缺列才補，不覆蓋既有調整）
    try:
        from database import SessionLocal
        from policies import seed_policies
        with SessionLocal() as _s:
            seed_policies(_s)
    except Exception as e:
        logger.warning(f"seed_policies: {e}")
    # 種子組織制職務權限（缺列才補，不覆蓋既有調整；子專案 2）
    try:
        from database import SessionLocal
        from permissions.catalog import seed_job_role_permissions
        with SessionLocal() as _s:
            seed_job_role_permissions(_s)
    except Exception as e:
        logger.warning(f"seed_job_role_permissions: {e}")
    # 子專案 4A：每個組織複製一份職務、回填 users.job_role_id（可重跑，判斷結果不變）
    try:
        from database import SessionLocal
        from permissions.org_roles import backfill_org_roles
        with SessionLocal() as _s:
            n = backfill_org_roles(_s)
        if n:
            logger.info(f"backfill_org_roles: 回填 {n} 位成員的 job_role_id")
    except Exception as e:
        logger.warning(f"backfill_org_roles: {e}")
    # 子專案 5：舊授權表 camera_access 一次性退場。失敗要讓服務起不來（部署會退回前一版），
    # 不可以吞掉例外：在新舊資料不一致的狀態下對外服務，會有人看不到或多看到相機。
    from database import SessionLocal
    from permissions.retire import retire_legacy_access
    with SessionLocal() as _s:
        retire_legacy_access(_s)
    # 回收上一個進程留下的 GDrive 下載孤兒（部署／SIGKILL 會讓它們永遠停在
    # downloading）。必須在開放流量前做，否則使用者會看到永遠不動的進度條。
    try:
        from services.gdrive_pipeline import reap_orphaned_gdrive_jobs
        reap_orphaned_gdrive_jobs()
    except Exception as e:
        logger.warning(f"reap_orphaned_gdrive_jobs: {e}")
    # 啟動相機開機 LINE 推播背景工作
    from services.camera_notifier import start_camera_notifier
    global _NOTIFIER_TASK
    _NOTIFIER_TASK = asyncio.create_task(start_camera_notifier())
    # 啟動計費 v2 帳單排程（啟動時補跑一次，之後每天台北 00:10）。
    # 2026-08-20 版的用量採集（billing_usage）已隨計費 v2 下架，舊表留在 DB 不再寫入。
    from services.billing_v2 import start_billing_scheduler
    global _BILLING_TASK
    _BILLING_TASK = asyncio.create_task(start_billing_scheduler())
    # 暫停訂閱的停拍／恢復：Camera Backend 剛好連不上時由這裡補送
    from services.service_hold import start_service_hold_loop
    global _SERVICE_HOLD_TASK
    _SERVICE_HOLD_TASK = asyncio.create_task(start_service_hold_loop())
    # 縮時任務背景同步：使用者不開任務頁也會轉態並收到 LINE 完成通知
    from services.job_notifier import start_job_sync_loop
    global _JOB_SYNC_TASK
    _JOB_SYNC_TASK = asyncio.create_task(start_job_sync_loop())

@app.on_event("shutdown")
async def shutdown():
    """優雅關機：把進行中的 GDrive 下載標記為 interrupted，讓它們可被續傳。

    Docker 送 SIGTERM 後預設有 10 秒寬限，足夠寫一筆 DB。走不到這裡的情況（SIGKILL、
    斷電）由啟動時的 reap_orphaned_gdrive_jobs() 兜底。
    """
    try:
        from services.gdrive_pipeline import shutdown_gdrive_jobs
        await shutdown_gdrive_jobs()
    except Exception as e:
        logger.warning(f"shutdown_gdrive_jobs: {e}")


from routers import auth, invites, users, support, admin, jobs, gdrive, video_share, cameras, camera_media, camera_notify, camera_projects, line_webhook, invitations, public_camera, billing, line_bind, role_policy_api, access_requests, permission_admin, me_permissions, orgs
app.include_router(auth.router)
app.include_router(invites.router)
app.include_router(users.router)
app.include_router(users.users_router)
app.include_router(support.router)
app.include_router(permission_admin.router)
app.include_router(orgs.router)      # /orgs：組織與職務管理（子專案 4A）
app.include_router(orgs.cam_router)  # /camera-ownership、/camera-overview；不在 /cameras 前綴下
app.include_router(admin.router)
app.include_router(role_policy_api.router)
app.include_router(me_permissions.router)  # /me/permissions；與 /role-policies/me 不相交
app.include_router(jobs.router)
app.include_router(gdrive.router)
app.include_router(video_share.router)
app.include_router(billing.router)  # 前綴 /billing 與 cameras 的 /cameras 不相交，順序對兩者無影響
app.include_router(public_camera.router)  # 必須在 cameras 前（避免 /{camera_id}/{path} catch-all 攔截）
# cameras.router 含 /cameras/{camera_id}/{path} 通用代理，其他 /cameras 底下的 router 都要排在它前面
app.include_router(camera_projects.router)
app.include_router(camera_notify.router)
app.include_router(camera_media.router)
app.include_router(cameras.router)
app.include_router(cameras.precheck_router)  # GET /timelapse-prechecks/{id}：不在 /cameras 前綴下，通用 proxy 接不到
app.include_router(line_webhook.router)
app.include_router(invitations.router)
app.include_router(line_bind.router)
app.include_router(access_requests.router)  # 前綴 /access-requests，不與 /cameras 的 catch-all 相交

from fastapi import Request
from fastapi.responses import JSONResponse

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    import traceback
    logger.error(f"Unhandled exception: {exc}\n{traceback.format_exc()}")
    # F-10：不外洩內部細節（路徑/SQL/上游回應）；CORS 交由中介層處理
    return JSONResponse(
        status_code=500,
        content={"detail": "伺服器發生錯誤，請稍後再試"},
    )

@app.get("/health")
def health():
    return {"status": "ok", "service": "symotus-auth"}


from fastapi import Depends
from sqlalchemy.orm import Session as _Session
from database import get_db
from auth import get_current_user


@app.get("/policies")
def public_policies(db: _Session = Depends(get_db), _user=Depends(get_current_user)):
    """功能權限政策（任何登入者可讀，供前端 UI gating；安全判斷仍在後端各 gate）"""
    from policies import get_policies, FEATURE_DEFAULTS
    pols = get_policies(db)
    order = [k for k, _, _ in FEATURE_DEFAULTS]
    return [{"feature_key": k, "min_level": pols[k]["min_level"], "enabled": pols[k]["enabled"]}
            for k in order if k in pols]


@app.get("/version")
def version():
    """回傳後端版本碼（CI build 時蓋的 YYYYMMDDHHMM，未設為 'dev'），供前端啟動時比對是否更新"""
    return {"version": settings.BUILD_VERSION, "service": "symotus-auth"}


if __name__ == "__main__":
    import uvicorn, os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port)
