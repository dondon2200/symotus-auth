---
name: auth-migration
description: 改 symotus-auth 的資料庫 schema：Alembic migration 寫法、向前相容的部署順序、SQLite 測試限制、正式庫套用方式。任何新增表、欄位、索引、約束都用這個。
---

# Schema 變更

## 作法（Alembic）
1. 改 `models.py`。
2. 在 `schema_migrations/versions/` 加一個檔 `NNNN_<snake_name>.py`（`revision`、`down_revision` 接上一號），照 `0002_camera_notify_prefs.py` 的寫法；開頭 docstring 寫為什麼。搬資料用 `op.execute()` 寫在同一個 migration。
3. auth 啟動時 `services/schema.py` 會自動 `upgrade head`，**失敗就不啟動**，由部署流程退回前一版；不要再在 `main.py` 寫 `create_all` 或 `ALTER`。
4. `0001_baseline.py` 負責把舊 startup 維護的庫接進來，不要改它。`migrations/*.sql` 是 2026-12 之前的紀錄，不再新增。

## 向前相容的順序（正式站 push 即部署，沒有 staging）
1. 先加欄位（nullable 或有 default），不碰舊欄位 → 部署。
2. 程式改成同時寫新舊欄位、讀新欄位 → 部署。
3. 回填舊資料（`scripts/` 放一次性腳本，寫法見 `scripts/backfill_gdrive_job_names.py`，要有 `--dry-run`）。
4. 加約束、移除舊欄位 → 部署（至少隔一版：退版時舊程式要能在新 schema 上跑）。
不要在同一版同時改 schema 與改語意；migration 失敗時站台還要能跑。

## 常用型別慣例
- 金額：整數最小單位或 `NUMERIC`，不用 float；百分比用整數基點（`commission_percent_bps`，1250 = 12.5%）。
- 時間：`timestamptz`，寫入 UTC；naive 時間是災難來源。
- 狀態：字串 enum 加 CHECK，或在程式層以常數集合檢查；狀態機規則寫在 service（見 `services/billing_v2.py`）。
- 「同一期只能有一張有效」這種規則用**部分唯一索引**：`CREATE UNIQUE INDEX ... ON t (a, b) WHERE status <> 'void'`，既是約束也是小索引。
- 大表加索引用 `CREATE INDEX CONCURRENTLY`（不能在 transaction 裡，要用 `with op.get_context().autocommit_block():`）。

## SQLite 測試的限制
- `tests/conftest.py` 只建 `_TABLES` 列出的表；PostgreSQL 專屬的 `ARRAY`、部分索引語法在 SQLite 可能建不起來。新 model 加進 `_TABLES`，無法建的欄位用 JSON 或在測試 mock。
- 鎖機狀態有 10 秒程序內快取，conftest 的 autouse fixture 每題都 `invalidate_lock_cache()`；寫新快取時比照做。

## 完成檢查
- [ ] `TEST_PG_URL=postgresql://… pytest tests/test_schema_migrations.py -q` 全綠：空庫升級後與 `models.py` 一致（漏寫 migration 會紅）、舊庫能升級、可重跑
- [ ] 有搬資料的，在同一個檔加一題驗證搬完的結果
- [ ] `pytest -q` 全綠；部署順序寫進 PR 描述
