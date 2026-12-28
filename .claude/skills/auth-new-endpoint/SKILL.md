---
name: auth-new-endpoint
description: 在 symotus-auth 新增一個 FastAPI 端點或 router：相依注入、角色與相機權限閘門、計費鎖機閘門、錯誤碼格式、main.py 的掛載順序、測試。任何新 API 都用這個。
---

# 新增端點

## 放哪裡
- 既有領域就加在對應 router（`routers/auth.py`、`cameras.py`、`camera_media.py`、`camera_notify.py`、`camera_projects.py`、`jobs.py`、`gdrive.py`、`video_share.py`、`orgs.py`、`billing.py`、`invitations.py`、`line_bind.py`、`line_webhook.py`、`admin.py`、`users.py`、`support.py`、`public_camera.py`）。
- 新領域才開新檔，並在 `main.py` 底部 `app.include_router(...)`。**順序有意義**：`public_camera` 必須在 `cameras` 之前（`/cameras/{id}/{path}` 是 catch-all 代理）；不在 `/cameras/` 底下的 Camera Backend 端點要另開 router（例：`cameras.precheck_router` 的 `GET /timelapse-prechecks/{id}`）。

## 相依注入
```python
from database import get_db
from auth import get_current_user, require_role
@router.get("/things/{camera_id}")
def list_things(camera_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
```
- **`def` 還是 `async def`**：沒有要 `await` 的東西就用 `def`。用 `async def` 時，資料庫、密碼雜湊、檔案讀寫都要包進 `await run_in_threadpool(...)`，否則會卡住所有人的請求；`tests/test_no_blocking_db_in_async.py` 會擋。推播等不等結果的工作用 `services/background.py` 的 `spawn`。
- `get_current_user` 每請求重讀 DB（停用立即生效），不要快取使用者。
- 只限角色：`Depends(require_role("symotus_admin"))`。
- 對外公開的端點（分享連結、公開影片）放 `public_camera.py`／`video_share.py`，用 HMAC 簽章或 token，不吃 session。

## 閘門（缺一個就是資安洞）

1. **權限**：`require_perm(db, user, "動作", camera_id)`（`permissions/gate.py`），不允許會直接丟 HTTP 錯誤（看不到的相機回 404）。動作清單在 `permissions/catalog.py`；不綁相機的組織動作（`pair`、`members`…）不帶 `camera_id`，授權給別的組織時帶 `target_org_id`。
2. **打 Camera Backend**：通過權限後用 `await platform_camera_token(db)`（`permissions/scope.py`）。平台 token 看得到全部相機，所以清單類端點一定要用 `allowed_camera_ids()` 過濾，形狀不符就回空清單。
3. **計費鎖機**：任何路徑含 `{camera_id}` 的端點，要呼叫 `services.billing_v2.assert_camera_unlocked(db, user, camera_id)`，或在 `tests/test_billing_v2_lock_gate.py` 的 `EXEMPT` 登記並寫理由。該測試會盤點所有相機路由，漏掉就紅。
4. **限流**：登入／註冊／交換類端點用 `services/rate_limit.py`（login 10/min、register 5/min、exchange 30/min 的同一套）。

## 錯誤回應
- 用 `HTTPException(status, detail={"code": "SNAKE_CASE", "message": "…"})` 的既有格式；前端只認 `code`。例：`CAMERA_LOCKED`（403）、`BILL_IN_PENDING_REPORT`（409）。
- 不要把例外字串回給客戶端（F-10）；log 裡寫詳細，回應寫通用。
- 404 與 403 的選擇：對方不該知道資源存在就回 404。

## 稽核
- 會改變帳號、權限、計費、相機綁定的動作寫 `audit.py` 的 audit log（誰、何時、改什麼、前後值）。

## 測試
- `tests/conftest.py` 用 SQLite 自組最小 app，只建 `_TABLES` 列出的表：新增 model 要把 `__table__` 加進去；PostgreSQL 專屬型別（`ARRAY`）在 SQLite 建不起來，要避開或在測試裡 mock。
- 新端點至少三題：正常、無權限（403／404）、閘門（鎖機或層級不足）。
- 指令：`pip install -r requirements-dev.txt && pytest -q`。
