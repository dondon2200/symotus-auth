# Symotus Auth Service

Symotus 平台的認證、權限與計費中心：FastAPI + SQLAlchemy + PostgreSQL 16，以 docker compose 自架。

- 所有相機操作都經由這裡代理到 Camera Backend；Camera Backend 不判斷權限，**權限只在這裡判斷一次**。
- 開發規則與檔案地圖：[AGENTS.md](AGENTS.md)
- 全系統架構、部署現況：`../symotus-frontend/docs/AI_DEV_GUIDE.md`

## 本機開發

```bash
docker compose up -d --build                              # auth-service:8001 + postgres:5433
docker compose exec auth-service python init_admin.py     # 建第一個管理員，登入後立即改密碼
curl -s localhost:8001/health
```

不用 Docker 時（Python 3.11，另備 PostgreSQL）：

```bash
pip install -r requirements-dev.txt
uvicorn main:app --reload --port 8001                     # 啟動時自動升級 schema
```

> 程式裡的 Camera Backend 網址固定是正式站，本機跑起來也會連過去；沒設 `CAMERA_SERVICE_KEY` 時會被拒絕（403）。

## 測試

```bash
pytest -q
TEST_PG_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres pytest -q   # 連 migration 一起測
```

## 環境變數

定義在 `config.py` 與各 service；正式站的值由 symotus-frontend 的部署流程寫入，對照表見 `../symotus-frontend/docs/DEPLOY_CONFIG_CHECKLIST.md`。必填：

| 變數 | 用途 |
|---|---|
| `DATABASE_URL` | PostgreSQL 連線字串 |
| `JWT_SECRET` | JWT 與各種簽章網址 |
| `CAMERA_SERVICE_KEY` | 向 Camera Backend 換 token |
| `SPARK_API_KEY` | 縮時運算服務 |

祕鑰一律走環境變數，不寫進程式與文件。
