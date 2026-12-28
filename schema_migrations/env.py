"""Alembic 執行環境。啟動時由 services/schema.py 呼叫，也可手動下 `alembic ...`。"""
from alembic import context
from sqlalchemy import text

from database import engine
from models import Base

# 兩個容器同時啟動時只讓一個跑 migration，另一個等它做完再發現沒事可做。
_LOCK_ID = 7203641


def _include_object(obj, name, type_, reflected, compare_to):
    # 正式庫留有已下架功能的舊表（例如第一版計費），models 沒有它們；比對時不要產生 DROP。
    return not (type_ == "table" and reflected and compare_to is None)


def run_migrations_online() -> None:
    with engine.connect() as conn:
        context.configure(
            connection=conn,
            target_metadata=Base.metadata,
            include_object=_include_object,
        )
        # 整次 upgrade 是一個交易：任何一步失敗就全部退回，不會停在半套 schema。
        with context.begin_transaction():
            if conn.dialect.name == "postgresql":
                conn.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": _LOCK_ID})
                # 拿不到表鎖就失敗，不要無限期卡住（也擋住舊容器）
                conn.execute(text("SET LOCAL lock_timeout = '30s'"))
            context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("不支援離線模式：baseline 需要查詢現有欄位")
run_migrations_online()
