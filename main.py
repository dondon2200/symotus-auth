from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import time, logging, asyncio

from config import settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_JOB_SYNC_TASK = None  # 縮時任務背景同步（services/job_notifier），同樣要持強引用
_PERMISSION_SYNC_TASK = None  # 組織制權限同步（影子模式才實際執行），同樣要持強引用
_BILLING_TASK = None  # 模組層級，避免 asyncio.create_task 的回傳值被 GC 回收後任務無聲消失

app = FastAPI(
    title="Symotus Auth Service",
    description="權限管理服務",
    version="1.0.0",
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
    """啟動時等 DB 準備好再建表"""
    from database import engine
    from models import Base
    
    max_retries = 10
    for i in range(max_retries):
        try:
            logger.info(f"Connecting to DB (attempt {i+1}/{max_retries})...")
            Base.metadata.create_all(bind=engine)
            # 補上後來加的欄位（舊 DB 可能沒有）
            from sqlalchemy import text
            with engine.connect() as conn:
                for col, typ in [
                    ("video_url", "TEXT"),
                    ("error_message", "TEXT"),
                    ("image_count", "INTEGER"),
                    ("processing_time_secs", "TEXT"),
                    ("completed_at", "TIMESTAMP"),
                    ("video_duration_secs", "DOUBLE PRECISION"),
                    ("params", "TEXT"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS {col} {typ}"))
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            # 在 users 表加 camera_email（若尚未存在）
            from sqlalchemy import text
            with engine.connect() as conn:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS camera_email TEXT"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            # 確保 camera_invitations table 存在（新功能）
            with engine.connect() as conn:
                try:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS camera_invitations (
                            id SERIAL PRIMARY KEY,
                            token VARCHAR UNIQUE NOT NULL,
                            inviter_id INTEGER REFERENCES users(id),
                            camera_id INTEGER NOT NULL,
                            camera_name VARCHAR,
                            note TEXT,
                            permission_level VARCHAR DEFAULT 'photos_stream',
                            status VARCHAR DEFAULT 'pending',
                            invitee_id INTEGER REFERENCES users(id),
                            expires_at TIMESTAMP,
                            responded_at TIMESTAMP,
                            created_at TIMESTAMP DEFAULT NOW()
                        )
                    """))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"camera_invitations migration: {e}")

            # 補上 camera_invitations 後加的欄位（signup_limit 除外——見下方單一交易區塊，
            # 因為它需要跟「是否本次才新增」判斷與既有連結回填綁在同一個交易裡）
            with engine.connect() as conn:
                for col, typ, default in [
                    ("token", "VARCHAR", None),
                    ("permission_level", "VARCHAR", "'photos_stream'"),
                    ("invitee_id", "INTEGER", None),
                    ("expires_at", "TIMESTAMP", None),
                    ("responded_at", "TIMESTAMP", None),
                    ("is_public", "BOOLEAN", "FALSE"),
                    ("invitee_email", "VARCHAR", None),
                ]:
                    try:
                        if default:
                            conn.execute(text(f"ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS {col} {typ} DEFAULT {default}"))
                        else:
                            conn.execute(text(f"ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS {col} {typ}"))
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")

            # 最終審查修正 1（Important，複審後再修）：既有連結不得追溯獲得自助建帳能力，
            # 但「查欄位是否已存在」「ALTER 加欄位」「回填既有連結」原本分成三段、各自
            # 獨立 commit：中間任何一步失敗（這台主機的 auth 容器有 OOM-kill 前科、部署
            # 逾時被砍、連線拋例外都可能發生）都會停在「欄位已加上但沒回填」的半殘狀態，
            # 而且失敗只 logger.warning、服務照常啟動——下次啟動查到欄位已存在就永遠跳過
            # 回填，等於全平台歷史分享連結一路開放自助建帳（其中舊 full 連結甚至讓任何
            # 持有連結的人建帳取得該相機完整管理權）。原本的存在性查詢也沒有 table_schema
            # 過濾，多 schema 環境可能誤判為「已存在」而跳過回填。
            #
            # 改法：PostgreSQL 的 DDL 具交易性，把「查存在 → ALTER → 回填」收進同一個
            # engine.begin() 交易：任何一步噴例外就整組 rollback（連 ALTER 也一起撤銷），
            # 下次啟動會查到欄位仍不存在、乾淨地整組重來，不會停在半殘狀態。回填只在
            # 「這次交易裡欄位才第一次被加上」（existed 為 False）時執行一次；之後每次
            # 重啟欄位早已存在、existed 為 True，不會誤傷部署後才新建、尚未指定對象的
            # NULL 連結（那些連結的 signup_limit 應維持 NULL，由 _signup_limit() 視為 10）。
            try:
                with engine.begin() as conn:
                    existed = conn.execute(text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name='camera_invitations' AND column_name='signup_limit'"
                    )).fetchone() is not None
                    conn.execute(text(
                        "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS signup_limit INTEGER"
                    ))
                    if not existed:
                        conn.execute(text(
                            "UPDATE camera_invitations SET signup_limit = 0 WHERE signup_limit IS NULL"
                        ))
                if not existed:
                    logger.info(
                        "camera_invitations.signup_limit 為本次新增欄位，已於同一交易內回填"
                        "既有連結 signup_limit=0（不得追溯獲得自助建帳能力）"
                    )
            except Exception as e:
                logger.warning(f"schema migration signup_limit 欄位新增／回填失敗，整組已 rollback，下次啟動會重試：{e}")

            # camera_invitations.signup_count 需要 NOT NULL，通用迴圈寫不出來，單獨補
            with engine.connect() as conn:
                try:
                    conn.execute(text("ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS signup_count INTEGER DEFAULT 0 NOT NULL"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")

            # 補上 camera_access.permission_level
            with engine.connect() as conn:
                try:
                    conn.execute(text("ALTER TABLE camera_access ADD COLUMN IF NOT EXISTS permission_level VARCHAR DEFAULT 'photos_stream' NOT NULL"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            with engine.connect() as conn:
                try:
                    conn.execute(text("ALTER TABLE camera_access ADD COLUMN IF NOT EXISTS notify_on_online BOOLEAN DEFAULT TRUE NOT NULL"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            # 補上 users.engineering_mode（工程模式，2026-10-05）
            with engine.connect() as conn:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS engineering_mode BOOLEAN DEFAULT FALSE NOT NULL"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            # 補上 users.jobs_view_all（可讀取全部縮時影片，2026-10-26）
            with engine.connect() as conn:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS jobs_view_all BOOLEAN DEFAULT FALSE NOT NULL"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            with engine.connect() as conn:
                try:
                    conn.execute(text("ALTER TABLE camera_access ADD COLUMN IF NOT EXISTS invitation_id INTEGER"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            # 組織制權限（2026-12-02，子專案 2）：新表由 create_all 建立，既有表補欄位
            with engine.connect() as conn:
                try:
                    for stmt in (
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS org_id INTEGER",
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS job_role VARCHAR",
                        "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS org_id INTEGER",
                        # 子專案 4A：每個組織自己的職務、組織邀請、授權來源
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS job_role_id INTEGER",
                        "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS org_id INTEGER",
                        "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS job_role_id INTEGER",
                        "ALTER TABLE camera_grants ADD COLUMN IF NOT EXISTS source VARCHAR NOT NULL DEFAULT 'sync'",
                    ):
                        conn.execute(text(stmt))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")
            # 索引獨立一個交易：PostgreSQL 的 DDL 是交易式的，索引失敗不可連帶回滾欄位
            with engine.connect() as conn:
                try:
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_org_id ON users (org_id)"))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 建索引失敗（略過，可能是權限不足或鎖表）：{e}")
            # 單一 admin 組織的資料庫層不變量（create_all 不會替既有表補索引）
            with engine.connect() as conn:
                try:
                    conn.execute(text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_single_admin "
                        "ON organizations (tier) WHERE tier = 'admin'"
                    ))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"schema migration 建 admin 組織唯一索引失敗（略過，可能已有重複資料）：{e}")

            # 補上 gdrive_jobs 新流程欄位（OAuth + Picker）並放寬 folder_url
            with engine.connect() as conn:
                for stmt in [
                    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS folder_id VARCHAR",
                    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS folder_name VARCHAR",
                    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS google_refresh_token VARCHAR",
                    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS job_params TEXT",
                    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS downloaded_at TIMESTAMP",
                    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP",
                    # 舊任務沒記完成時間：終態那次寫入的 updated_at 是最接近的估計
                    "UPDATE gdrive_jobs SET completed_at = updated_at "
                    "WHERE completed_at IS NULL AND status IN ('completed', 'failed')",
                    "ALTER TABLE gdrive_jobs ALTER COLUMN folder_url DROP NOT NULL",
                    """CREATE TABLE IF NOT EXISTS google_drive_credentials (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
                        refresh_token VARCHAR NOT NULL,
                        google_email VARCHAR,
                        scope VARCHAR,
                        created_at TIMESTAMP DEFAULT NOW(),
                        updated_at TIMESTAMP DEFAULT NOW()
                    )""",
                ]:
                    try:
                        conn.execute(text(stmt))
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")

            # 補上 invite_tokens 的角色 + 預綁 Camera Backend 帳號欄位
            with engine.connect() as conn:
                for stmt in [
                    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS intended_role VARCHAR NOT NULL DEFAULT 'end_user'",
                    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS camera_email VARCHAR",
                    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS camera_user_id INTEGER",
                ]:
                    try:
                        conn.execute(text(stmt))
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        logger.warning(f"schema migration 補欄位失敗（略過，可能是權限不足或鎖表）：{e}")

            # user_line_accounts 多對多改版（2026-09-01）：
            # 1) 拆掉 line_user_id 全域唯一（SQLAlchemy unique=True 在 PG 的預設約束名）
            # 2) 補 is_active（作用中帳號；無 active 列時由 webhook _resolve_user 執行期自動遞補，
            #    故不需要資料回填 UPDATE）
            # 3) 補 (user_id, line_user_id) 複合唯一與 line_user_id 查詢索引
            # 失敗只記警告不擋啟動，與其他區塊同慣例。
            with engine.connect() as conn:
                for stmt in [
                    "ALTER TABLE user_line_accounts DROP CONSTRAINT IF EXISTS user_line_accounts_line_user_id_key",
                    "ALTER TABLE user_line_accounts ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT FALSE",
                    """CREATE UNIQUE INDEX IF NOT EXISTS uq_user_line_accounts_user_line
                        ON user_line_accounts (user_id, line_user_id)""",
                    """CREATE INDEX IF NOT EXISTS ix_user_line_accounts_line_user_id
                        ON user_line_accounts (line_user_id)""",
                ]:
                    try:
                        conn.execute(text(stmt))
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        logger.warning(f"user_line_accounts 多對多 migration 失敗（略過）：{e}")

            # 官網方案上架（2026-11-16，修改清單 #11）：半年約、一次性費用、方案內容。
            # 見 frontend docs/superpowers/specs/2026-11-16-official-plans-design.md §8 與
            # migrations/2026-11-16_official_plans.sql（同內容，留紀錄）。唯一鍵改成含 kind，
            # 不然一次性帳單會和第一期月費撞 (subscription_id, period_start)。失敗只記警告不擋啟動。
            with engine.connect() as conn:
                for stmt in [
                    "ALTER TABLE billing_plans_v2 ADD COLUMN IF NOT EXISTS one_time_fee INTEGER",
                    "ALTER TABLE billing_plans_v2 ADD COLUMN IF NOT EXISTS one_time_label VARCHAR(50)",
                    "ALTER TABLE billing_plans_v2 ADD COLUMN IF NOT EXISTS features TEXT",
                    "ALTER TABLE billing_subscriptions_v2 ADD COLUMN IF NOT EXISTS one_time_fee INTEGER",
                    "ALTER TABLE billing_subscriptions_v2 ADD COLUMN IF NOT EXISTS one_time_label VARCHAR(50)",
                    "ALTER TABLE billing_bills ADD COLUMN IF NOT EXISTS kind VARCHAR NOT NULL DEFAULT 'period'",
                    "ALTER TABLE billing_bills ADD COLUMN IF NOT EXISTS label VARCHAR(50)",
                    "ALTER TABLE billing_bills DROP CONSTRAINT IF EXISTS uq_billing_bill_sub_period",
                    """DO $$ BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_billing_bill_sub_kind_period') THEN
                            ALTER TABLE billing_bills ADD CONSTRAINT uq_billing_bill_sub_kind_period
                                UNIQUE (subscription_id, kind, period_start);
                        END IF;
                    END $$""",
                ]:
                    try:
                        conn.execute(text(stmt))
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        logger.warning(f"官網方案 migration 失敗（略過）：{e}")

            # timelapse_jobs 的切日函式索引（給既有環境用）。models.py 的
            # __table_args__ 只對「create_all 新建的表」有效，正式庫這張表已存在、
            # 已有資料，create_all 不會替既有表補索引，所以這裡另外補一次。
            # 目前表只有 22 列，感覺不到差別；這是為成長預先準備，不是解決現在的
            # 效能問題。失敗只記警告不擋啟動——沒有索引查詢仍然正確，只是變慢。
            with engine.connect() as conn:
                try:
                    conn.execute(text(
                        """CREATE INDEX IF NOT EXISTS ix_timelapse_jobs_effective_time
                            ON timelapse_jobs (COALESCE(completed_at, created_at))"""
                    ))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.warning(f"timelapse_jobs 切日函式索引補建失敗（不影響正確性，只是查詢較慢）：{e}")

            # timelapse_jobs.completed_at：這張表在正式庫已存在且有資料，
            # create_all 不會補欄位。若 ALTER 失敗，SQLAlchemy 之後對 TimelapsJob
            # 的每次查詢都會 SELECT 一個不存在的欄位 → /jobs 相關功能全部 500，
            # 所以同樣要自我檢查、大聲示警。
            with engine.connect() as conn:
                try:
                    conn.execute(text(
                        "SELECT completed_at, video_duration_secs FROM timelapse_jobs LIMIT 1"
                    ))
                except Exception as e:
                    logger.error(
                        "timelapse_jobs 缺少 completed_at 或 video_duration_secs 欄位，"
                        "/jobs 與計費用量採集將失效，請人工檢查 migration：" + str(e)
                    )

            logger.info("DB connected and tables created!")
            # 種子功能權限政策（缺列才補，不覆蓋既有調整）
            try:
                from database import SessionLocal
                from policies import seed_policies
                with SessionLocal() as _s:
                    seed_policies(_s)
            except Exception as e:
                logger.warning(f"seed_policies: {e}")
            # 種子角色權限政策（缺列才補，不覆蓋既有調整）
            try:
                from database import SessionLocal
                from role_policies import seed_role_policies
                with SessionLocal() as _s:
                    seed_role_policies(_s)
            except Exception as e:
                logger.warning(f"seed_role_policies: {e}")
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
            # 回收上一個進程留下的 GDrive 下載孤兒（部署／SIGKILL 會讓它們永遠停在
            # downloading）。必須在開放流量前做，否則使用者會看到永遠不動的進度條。
            try:
                from routers.jobs import reap_orphaned_gdrive_jobs
                reap_orphaned_gdrive_jobs()
            except Exception as e:
                logger.warning(f"reap_orphaned_gdrive_jobs: {e}")
            # 啟動相機開機 LINE 推播背景工作
            from services.camera_notifier import start_camera_notifier
            asyncio.create_task(start_camera_notifier())
            # 啟動計費 v2 帳單排程（啟動時補跑一次，之後每天台北 00:10）。
            # 2026-08-20 版的用量採集（billing_usage）已隨計費 v2 下架，舊表留在 DB 不再寫入。
            from services.billing_v2 import start_billing_scheduler
            global _BILLING_TASK
            _BILLING_TASK = asyncio.create_task(start_billing_scheduler())
            # 縮時任務背景同步：使用者不開任務頁也會轉態並收到 LINE 完成通知
            from services.job_notifier import start_job_sync_loop
            global _JOB_SYNC_TASK
            _JOB_SYNC_TASK = asyncio.create_task(start_job_sync_loop())
            # 組織制權限：shadow／new 模式每小時從舊表同步（legacy 模式下迴圈空轉）
            from permissions.sync import start_permission_sync_loop
            global _PERMISSION_SYNC_TASK
            _PERMISSION_SYNC_TASK = asyncio.create_task(start_permission_sync_loop())
            # 組織制權限雙寫（S6）：動到 camera_access 的 commit 後背景同步新表
            from permissions.autosync import install as install_permission_autosync
            install_permission_autosync()
            break
        except Exception as e:
            logger.warning(f"DB not ready: {e}")
            if i < max_retries - 1:
                time.sleep(5)
            else:
                logger.error("Failed to connect to DB after all retries")
                raise

@app.on_event("shutdown")
async def shutdown():
    """優雅關機：把進行中的 GDrive 下載標記為 interrupted，讓它們可被續傳。

    Docker 送 SIGTERM 後預設有 10 秒寬限，足夠寫一筆 DB。走不到這裡的情況（SIGKILL、
    斷電）由啟動時的 reap_orphaned_gdrive_jobs() 兜底。
    """
    try:
        from routers.jobs import shutdown_gdrive_jobs
        await shutdown_gdrive_jobs()
    except Exception as e:
        logger.warning(f"shutdown_gdrive_jobs: {e}")


from routers import auth, invites, users, support, admin, jobs, cameras, line_webhook, invitations, public_camera, billing, line_bind, role_policy_api, access_requests, permission_admin, me_permissions, orgs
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
app.include_router(billing.router)  # 前綴 /billing 與 cameras 的 /cameras 不相交，順序對兩者無影響
app.include_router(public_camera.router)  # 必須在 cameras 前（避免 /{camera_id}/{path} catch-all 攔截）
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
