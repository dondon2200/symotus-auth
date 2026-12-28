"""啟動時把資料庫 schema 升到最新版（Alembic）。

取代 main.py 原本約 400 行的 create_all＋ALTER。差別：以前每一句失敗都只記警告、服務照常
啟動，會在缺欄位的狀態下對外服務；現在失敗就不啟動，由部署流程的健康檢查退回前一版。
"""
import logging
import time
from pathlib import Path

from sqlalchemy.exc import OperationalError

logger = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parent.parent


def upgrade_to_head() -> None:
    from alembic import command
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from database import engine

    cfg = Config(str(_ROOT / "alembic.ini"))
    known = {r.revision for r in ScriptDirectory.from_config(cfg).walk_revisions()}
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    if current and current not in known:
        # 部署失敗退回前一版映像時會走到這裡：資料庫已被新版升級，舊程式不認得那個 revision。
        # migration 一律先加後刪（見 auth-migration skill），所以舊程式仍能在新 schema 上跑。
        logger.warning(f"資料庫 revision {current} 比這版程式新，略過 schema 升級")
        return
    command.upgrade(cfg, "head")


def wait_for_db(max_retries: int = 10, delay: float = 5) -> None:
    """只重試「連不上」；migration 本身的錯誤重試沒有意義，直接往外拋。"""
    from database import engine

    for i in range(max_retries):
        try:
            logger.info(f"Connecting to DB (attempt {i + 1}/{max_retries})...")
            with engine.connect():
                return
        except OperationalError as e:
            logger.warning(f"DB not ready: {e}")
            if i == max_retries - 1:
                raise
            time.sleep(delay)
