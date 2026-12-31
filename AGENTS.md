# symotus-auth — 給 AI 助手與新進工程師

這是 Symotus 平台的**認證、權限與計費中心**（FastAPI + SQLAlchemy + PostgreSQL 16）。所有 Camera Backend（`user.symotus.com`，外部黑箱）的相機操作都經由這裡代理，權限只在這裡判斷一次。

# 語言規範（必守）

本專案所有回報、溝通、提問、進度說明、計畫與文件、commit 訊息、程式碼註解一律使用**繁體中文（台灣用語）**；不使用簡體字、日文，也不整段用英文。程式碼、指令、檔名、API 路徑、錯誤訊息原文與專有技術名詞可保留英文。

## 先讀
- 全系統架構、帳號層級模型、部署現況、雷區：`../symotus-frontend/docs/AI_DEV_GUIDE.md`（跨 repo 的權威上手文件）。
- 本 repo 部署：`symotus-auth_DEPLOYMENT.md`。計費 v2 規格：`../symotus-frontend/docs/superpowers/specs/2026-10-07-camera-subscription-billing-design.md`。
- 本機開發與環境變數：`README.md`。

## 地圖
| 想找 | 看這裡 |
|---|---|
| 登入、refresh token 輪替、一次性碼交換 | `routers/auth.py`、`auth.py`、`services/rate_limit.py`（限流） |
| **權限判斷** | `permissions/engine.py`（規則）、`gate.py`（端點用的 `require_perm`）、`scope.py`（可見範圍、平台 token）、`catalog.py`（動作與預設職務）、`writes.py`（寫入授權與歸屬） |
| 相機代理 | `routers/cameras.py`、`services/camera_backend.py`；寫入路徑對應的動作在 `policies.py` 的 `feature_for_write` 與 `permissions/actions.py` |
| 相機影像、照片打包 | `routers/camera_media.py`、`services/image_proxy.py`、`services/photo_archive.py` |
| 組織、職務、授權管理 | `routers/orgs.py`、`permissions/org_roles.py` |
| 計費 v2 | `routers/billing.py`、`services/billing_v2.py`、`services/billing_dates.py` |
| 暫停訂閱的停拍／恢復 | `services/service_hold.py`（表 `camera_service_holds`、背景補送） |
| LINE webhook、綁定 | `routers/line_webhook.py`、`routers/line_bind.py` |
| 通知 | `routers/camera_notify.py`、`services/notify_prefs.py`、`services/camera_notifier.py`、`services/job_notifier.py`；背景推播用 `services/background.py` 的 `spawn` |
| 縮時任務、影片分享 | `routers/jobs.py`、`routers/video_share.py`、`services/spark_jobs.py` |
| Google Drive 匯入（可續傳） | `routers/gdrive.py`、`services/gdrive_pipeline.py`、`services/google_oauth.py` |
| 公開分享（HMAC 簽章媒體網址） | `routers/public_camera.py` |
| 模型、schema、稽核 | `models.py`、`schemas.py`、`audit.py`、`schema_migrations/`（Alembic）；`migrations/` 是 2026-12 之前的舊 SQL，只當紀錄 |
| 測試 | `tests/`（SQLite，`conftest.py` 自組最小 app；`test_schema_migrations.py` 要 PostgreSQL） |

## 規則
1. 相機權限只在這裡判斷：端點先 `require_perm(...)`，通過後才用平台 token（`platform_camera_token`）打 Camera Backend。順序反過來就是越權。
2. 任何含 `{camera_id}` 的路由都要過計費鎖機閘門或登記豁免，`tests/test_billing_v2_lock_gate.py` 會盤點。
3. 祕鑰一律 env；錯誤回應用 `{code, message}`，不回例外字串。
4. 金額整數或 NUMERIC；時間存 UTC；帳單日期用「起始日 + n 月」。
5. CI 會跑 `pytest`（含 PostgreSQL migration），不過就不建映像；push 前本機仍要先全綠。
6. `async def` 端點裡不可直接碰資料庫：不需要 `await` 的端點寫成 `def`，需要的用 `await run_in_threadpool(...)`（`tests/test_no_blocking_db_in_async.py` 會擋）。
7. 未獲使用者允許不 push；涉及祕鑰先設 GitHub secret 再推。

## Repo-local skills（`.claude/skills/`）
做下列事情前先讀對應的 SKILL.md，它寫了要改哪些檔、要過哪些測試、常踩的坑：
- `auth-new-endpoint`：新增端點或 router。
- `auth-migration`：改 schema。
- `auth-feature-policy`：新增或調整權限動作、寫入路徑對應。
- `auth-line-webhook-command`：LINE 指令與通知。
- `auth-billing-v2-change`：計費規則。
- `auth-test-and-ship`：測試、本機啟動、出貨。
前端對應的 skills 在 `../symotus-frontend/.claude/skills/`。
