# Changelog

所有重要更新都記錄在這裡，格式參考 [Keep a Changelog](https://keepachangelog.com/zh-TW/1.0.0/)。

---

## [Unreleased]

### Added
- **暫停訂閱時相機一併停拍、停上傳，恢復時一併恢復**（2026-12-31，`services/service_hold.py`、`routers/billing.py`）：新表 `camera_service_holds`（migration 0003）記錄想要的狀態，Camera Backend 連不上時由背景工作補送；新增 `GET/POST /billing/admin/subscriptions/{id}/service-hold`，訂閱回應多 `service_hold`。上線前就已暫停的訂閱不會自動停拍

### Security
- 通用相機代理的 `service-hold` 只開放平台管理員，其他角色一律 403（2026-12-31）
- Spark 回呼 `POST /jobs/gdrive/callback/{id}` 要帶簽章 ticket 或金鑰、`PUT /jobs/internal/{id}` 要帶 `CAMERA_SERVICE_KEY`，否則拒絕（2026-12-28）
- 登入限流的用戶端 IP 改由代理鏈右邊往左判定，偽造 `X-Forwarded-For` 不再能取得新額度（`services/rate_limit.py`）
- 相依套件升級，`pip-audit` 無已知弱點

### Changed
- **舊權限退場（組織制子專案 5）**：只剩組織制規則；`camera_access` 等舊表保留但不再使用。規格與部署前檢查見 symotus-frontend `docs/superpowers/specs/2026-12-02-org-permission-model-design.md`「子專案 5 實作紀錄」
- schema 改由 Alembic 管理（`schema_migrations/`），取代 startup 的 `create_all`＋`ALTER`；升級失敗就不啟動
- async 端點裡的資料庫查詢與密碼雜湊移到工作執行緒，慢查詢不再卡住其他人的請求；`tests/test_no_blocking_db_in_async.py` 把關
- 照片、影片代理改成邊收邊送，傳輸期間不佔用資料庫連線
- 暫停／結束訂閱時，先向 Camera Backend 查完序號才鎖資料列
- CI 先跑測試（含真的 PostgreSQL），不過就不建映像
- `routers/jobs.py`、`routers/cameras.py` 拆成 `gdrive`、`video_share`、`camera_media`、`camera_notify`、`camera_projects` 與對應的 services

### Added
- `camera_notify_prefs` 表與 `GET/PUT /admin/notify-prefs`
- `POST /access-requests/lookup` 有權限時，平台管理員（`symotus_admin`）額外回傳 `matched_by`、`replacement_candidate`、`current_serial`、`ip_address`，供前端辨識換機；其他人與沒有權限時回應不變

### Removed
- `/admin/camera-access*`、`/admin/camera-access-all`、`/admin/camera-access-by-user/*`、`/reseller/camera-access*`、`/reseller/cameras/*/access*`、`/reseller/managed-users`
- `/admin/policies*`、`/admin/role-policies*`、`/admin/permissions/{engine,diffs,sync,visibility}`
- `/admin/migrate/*`（改由 Alembic）、`POST /cameras/{id}/prepare-timelapse`（沒有呼叫者）

### Fixed
- 換過機的相機看不到舊機照片：照片清單、公開分享、打包下載、LINE 截圖改用 Camera Backend 的 `GET /api/cameras/{id}/photos`（`services/camera_photos.py`），不再用現任序號組資料夾路徑
- 單張照片的權限改看拍攝當下屬於哪台相機：同一台機器先後裝在不同相機時，不會讀到別台相機的照片
- 照片讀不到時回 503，不再回 0 張；打包下載會把讀不到的日期列進失敗清單，檔名改為 `photos_camera{id}_…`
- `init_admin.py` 建立的第一個管理員沒有所屬組織，登入後看不到任何東西
- 同一請求同時送達多次時只生效一次：分享連結註冊名額、存取申請與核准／拒絕、縮時完成通知、refresh token 換發、Drive 續傳（`tests/test_concurrent_requests.py`，需 `TEST_PG_URL`）
- 重新產生分享連結時，不再沿用已過期的舊連結
- 已完成的任務不會被晚到的 Spark 回報改回處理中或失敗

### Added
- **組織制權限子專案 4B-2：相機總覽與權限同步後端支援**（2026-12-11，`routers/orgs.py`、`routers/admin.py`）
  - `GET /camera-overview/{camera_id}/guests`：這台相機的訪客清單（分享連結取得者或無組織帳號），限平台成員
  - `DELETE /camera-overview/{camera_id}/guests/{user_id}`：撤銷訪客，需平台職務有 `grant` 動作；連同舊表推導列一併刪除（否則同步會補回），不刪自我授權列；寫稽核 `guest.revoke`
  - `GET /admin/permissions/engine` 多回 `updated_at`、`updated_by_name`（最後切換時間與切換者）
  - `GET /camera-overview` 每筆授權多回 `granted_by_org_id`，前端移交時據此精確計算會被撤銷的授權
- **組織制權限子專案 4A：組織與職務管理後端**（2026-12-10，`permissions/{catalog,org_roles,engine,sync,writes}.py`、`routers/{orgs,auth,me_permissions}.py`、`models.py`、`main.py`）
  - 每個組織各自一份職務（`org_job_roles`、`org_job_role_actions`），可新增、刪除、改權限；新增動作 `roles`（職務管理）。帳號以 `users.job_role_id` 指向自己組織的職務
  - 新 API `/orgs`：組織、職務、成員（建立帳號／改職務／停用／移動）、組織邀請、授權、客戶關係；`PUT /camera-ownership/{id}`、`GET /camera-overview`
  - 透過 API 寫入的授權標記 `camera_grants.source='manual'`，舊表同步不新增、不更新、不撤銷，也不據此補回客戶關係；換相機歸屬會撤銷舊二房東的授權（`ownership_changed`）
  - 啟動時回填：每個組織複製職務、補 `users.job_role_id`；判斷結果與上線前相同（正式庫已確認無層級禁止動作被設為允許）
  - 暫時防護：平台組織只能指派全權職務、二房東組織只能指派含管理員全部權限的職務（舊閘門仍只看 `users.role`），程式標「暫時防護（子專案 4A I1）」，舊閘門改走 engine 後移除
  - 計畫：symotus-frontend `docs/superpowers/plans/2026-12-10-org-permission-subproject4a-backend.md`；測試：`tests/test_org_roles.py`、`tests/test_orgs_api.py`、`tests/test_org_invite_register.py`、`tests/test_org_role_guard.py`
- **帳號旗標 `jobs_view_all`：可讀取全部縮時影片**（2026-10-26，`models.py`、`auth.py`、`routers/{admin,auth,jobs}.py`）
  - 開著的帳號在 `GET /jobs`、`GET /jobs/gdrive`、`GET /jobs/gdrive/{id}`、`POST /jobs/share` 看得到／可分享所有人的任務；`PUT/DELETE /jobs/{id}`、`POST(resume)/DELETE /jobs/gdrive/{id}` 不放寬，仍只有擁有者或 symotus_admin
  - `routers/jobs.py` 把讀路徑抽成 `_scope_for_read()`（admin 或旗標看全部），`_scope_to_user()` 只管寫入
  - 比照 `engineering_mode`：JWT claim、`/auth/me`、`GET/PUT /admin/users` 皆帶 `jobs_view_all`；startup 自動補欄位（`migrations/2026-10-26_users_jobs_view_all.sql`）
  - 原因：同事只需要看公司所有縮時影片，升 symotus_admin 權限太大
  - 設計：symotus-frontend `docs/superpowers/specs/2026-10-26-jobs-view-all-flag-design.md`；測試：`tests/test_jobs_view_all_flag.py`
- **縮時影片公開分享**（2026-10-14，`routers/jobs.py`、`auth.py`）
  - `POST /jobs/share {kind, job_id, days?}`：對已完成任務簽到期 ticket（預設 7 天、最長 30），回 `{url: FRONTEND_URL/video/{token}, expires_at}`；擁有者或 symotus_admin 才能簽
  - `GET /jobs/public/{token}` 回中繼資料、`GET /jobs/public/{token}/video[?download=1]` 串流自 Spark（支援 Range），皆不需登入；任務刪除或 ticket 過期即 404
  - 影片串流抽成 `_stream_spark_video()`，GDrive 下載與公開分享共用
- **縮時任務完成／失敗 LINE 通知與背景同步**（2026-10-14，`services/job_notifier.py`）
  - 任務轉終態（列表同步、PUT 查證、GDrive 輪詢、Spark 回呼）時推 LINE 給建立者所有 `is_active` 綁定；同任務 10 分鐘內只推一次；完成時間早於 24 小時不推
  - 每 `JOB_SYNC_INTERVAL`（預設 120 秒）把未結束的相機任務與已送 Spark 的 GDrive 任務向 Spark 對齊一次，使用者不開任務頁也會轉態並收到通知
  - 前端舊的「完成時通知我」按鈕打的 `/cameras/notify-job-complete` 從未存在，隨此一併移除
- **任務列表帶建立者**：`GET /jobs`、`GET /jobs/gdrive` 每筆多 `owner_id`、`owner_name`（full_name 優先，否則 username）

### Changed
- **縮時任務對所有 symotus_admin 可見**（2026-10-14，`routers/jobs.py`）
  - 新增 `_scope_to_user()`：symotus_admin 不套 `user_id` 過濾，其他角色維持只看自己的
  - 套用於 `GET/PUT/DELETE /jobs`、`GET /jobs/gdrive`、`GET/POST(resume)/DELETE /jobs/gdrive/{id}`；影片下載 ticket 原本就綁任務擁有者，不用改
  - 原因：jimmy_admin 登入後看不到 Super Admin 建的 Google Drive 縮時任務；管理員本就能操作全部相機，任務比照辦理
  - 測試：`tests/test_jobs_admin_visibility.py`

### Added
- **縮時送出前分析（precheck）輪詢代理**（2026-10-08，`routers/cameras.py`）
  - 新增 `GET /timelapse-prechecks/{precheck_id}` 轉發 Camera Backend 同名端點；先用使用者自己的 token，被拒再退 admin token（送出若是用 admin token 送的，CB 用使用者 token 查會 404）
  - `policies.py`：`timelapse-precheck` 歸入 `timelapse.create`（原本會落到 camera.settings，被分享者 403）

---

## [2026-06-02 ~ 2026-06-03]

### Fixed
- **`nas/images` endpoint 每次 500 crash** (`routers/cameras.py`)
  - 原因：`asyncio.gather` 使用但頂部缺少 `import asyncio`
  - 補上 import，日期資料夾並行查詢功能正式生效

- **`limit` 超過 30 時回傳 0 筆** (`routers/cameras.py`)
  - Camera Backend 單次最多回傳 30 筆，請求 `limit=150` 時直接回傳空陣列
  - 改為分批查詢：`CAM_MAX = 30`，loop 直到收集足夠筆數

- **Render 免費版 OOM 崩潰** (`routers/cameras.py`)
  - `asyncio.gather` 對 365 天資料夾一次發 365+ 個請求，耗盡 512MB 記憶體
  - 加 `asyncio.Semaphore(10)`：最多同時 10 個並發請求

### Added
- **Admin 撤銷任意支援授權** (`routers/support.py`)
  - 新增 `DELETE /support/admin/grants/{grant_id}`（需 `symotus_admin` 角色）
  - 原有的 `DELETE /support/grants/{id}` 只允許 reseller 撤銷自己的授權，admin 無法操作
  - 新端點讓 admin 可以強制撤銷任何 reseller 的授權

### Infrastructure
- `docker-compose.yml`：正式環境版，拉 GHCR 映像（`ghcr.io/dondon2200/symotus-auth:latest`）
- `Dockerfile`：python:3.11-slim，讀 PORT 環境變數，PORT=8001
- `.github/workflows/ci-cd.yml`：lint → smoke-test → release → deploy 四段式 CI/CD
- `docker-compose.ci.yml`：僅供 GitHub Actions smoke test 使用
- `ruff.toml`：忽略 E711/E712/E402 等 SQLAlchemy 正常寫法
- 部署目標：`https://auth.symotus.com`（尚未切換，目前仍在 Render）
