"""Alembic migration 對真正的 PostgreSQL 驗證（SQLite 跑不了這些 DDL）。

需要環境變數 TEST_PG_URL 指向可以建立／刪除資料庫的 PostgreSQL，沒設就略過；CI 會設。
例：TEST_PG_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
"""
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

PG = os.environ.get("TEST_PG_URL")
ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not PG, reason="未設定 TEST_PG_URL")


@pytest.fixture()
def pg():
    """每題一個獨立資料庫。"""
    name = f"schema_test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(PG, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(PG).set(database=name).render_as_string(hide_password=False)
    engine = create_engine(url)
    yield engine, url
    engine.dispose()
    with admin.connect() as c:
        c.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    admin.dispose()


def _alembic(url, *args):
    # 用子行程：database.engine 在匯入時就綁定 DATABASE_URL
    env = {**os.environ, "DATABASE_URL": url, "JWT_SECRET": "test", "PYTHONUTF8": "1"}
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, encoding="utf-8")


def _ok(r):
    assert r.returncode == 0, r.stdout + r.stderr


def _exec(engine, *stmts):
    with engine.begin() as c:
        for s in stmts:
            c.execute(text(s))


def _columns(engine, table):
    return {c["name"] for c in inspect(engine).get_columns(table)}


def _invitation(token):
    return (
        "INSERT INTO users (id, username, email, role) VALUES (1, 'u', 'u@test.com', 'reseller')",
        f"INSERT INTO camera_invitations (id, token, camera_id, inviter_id, permission_level) VALUES (1, '{token}', 7, 1, 'photos')",
    )


def test_空庫升級後與models一致_且可重跑(pg):
    engine, url = pg
    _ok(_alembic(url, "upgrade", "head"))
    _ok(_alembic(url, "upgrade", "head"))
    # models.py 改了卻沒寫 migration 時，這一行會紅
    _ok(_alembic(url, "check"))


def test_舊版startup維護的庫_不需stamp就能升級(pg):
    """模擬沒有 alembic_version、還缺幾個後來才加的欄位的既有庫。"""
    engine, url = pg
    _ok(_alembic(url, "upgrade", "0001"))
    _exec(
        engine,
        "DROP TABLE alembic_version",
        "DROP INDEX ix_users_org_id",
        "ALTER TABLE users DROP COLUMN org_id, DROP COLUMN jobs_view_all",
        "ALTER TABLE camera_invitations DROP COLUMN signup_limit",
        "ALTER TABLE billing_bills DROP CONSTRAINT uq_billing_bill_sub_kind_period",
        "CREATE TABLE billing_usage_legacy (id INTEGER)",
        *_invitation("old"),
    )
    _ok(_alembic(url, "upgrade", "head"))
    # 舊 startup 用 ALTER 補的欄位沒有外鍵（正式庫也是這樣），刻意不補：既有資料未必符合。
    # 除此之外不能有別的差異。
    r = _alembic(url, "check")
    diffs = re.findall(r"\('((?:add|remove|modify)_\w+)', ", r.stdout + r.stderr)
    assert r.returncode == 0 or (diffs and set(diffs) == {"add_fk"}), r.stdout + r.stderr
    assert {"org_id", "jobs_view_all"} <= _columns(engine, "users")
    with engine.connect() as c:
        # 既有分享連結不得追溯獲得自助建帳能力
        assert c.execute(text("SELECT signup_limit FROM camera_invitations")).scalar() == 0
        # 不認得的舊表要留著
        assert c.execute(text("SELECT count(*) FROM billing_usage_legacy")).scalar() == 0


def test_signup_limit早已存在時不回填(pg):
    engine, url = pg
    _ok(_alembic(url, "upgrade", "0001"))
    _exec(engine, "DROP TABLE alembic_version",
          *_invitation("new"))
    _ok(_alembic(url, "upgrade", "head"))
    with engine.connect() as c:
        assert c.execute(text("SELECT signup_limit FROM camera_invitations")).scalar() is None


def test_0002_由舊授權表回填開機通知開關(pg):
    engine, url = pg
    _ok(_alembic(url, "upgrade", "0001"))
    access = ("INSERT INTO camera_access (user_id, granted_by, camera_id, permission_level, notify_on_online) "
              "VALUES ({}, 1, {}, 'full', {})")
    _exec(engine,
          # 早期的庫沒有這個唯一約束，可能有重複列
          "ALTER TABLE camera_access DROP CONSTRAINT uq_camera_access_camera_user",
          "INSERT INTO users (id, username, email, role) VALUES (1, 'a', 'a@test.com', 'reseller'),"
          " (2, 'b', 'b@test.com', 'end_user')",
          access.format(1, 7, "false"), access.format(1, 7, "true"),   # 重複列：任一列開著就算開
          access.format(2, 7, "false"))
    _ok(_alembic(url, "upgrade", "head"))
    with engine.connect() as c:
        rows = c.execute(text("SELECT user_id, camera_id, enabled FROM camera_notify_prefs ORDER BY user_id")).all()
        assert [tuple(r) for r in rows] == [(1, 7, True), (2, 7, False)]
        # 舊表保留不刪，退回前一版映像時還讀得到
        assert c.execute(text("SELECT count(*) FROM camera_access")).scalar() == 3


def test_中途失敗整組退回(pg):
    engine, url = pg
    _exec(engine, "CREATE TABLE organizations (id SERIAL PRIMARY KEY, name VARCHAR, tier VARCHAR, status VARCHAR,"
                  " merged_into_id INTEGER, created_at TIMESTAMP, created_by INTEGER)",
          "INSERT INTO organizations (name, tier) VALUES ('a', 'admin'), ('b', 'admin')")
    assert _alembic(url, "upgrade", "head").returncode != 0   # 單一 admin 組織的唯一索引建不起來
    assert set(inspect(engine).get_table_names()) <= {"organizations", "alembic_version"}


def test_資料庫比程式新時照常啟動(pg):
    """回滾到前一版映像時，資料庫已經升到舊程式不認得的 revision；不能因此起不來。"""
    engine, url = pg
    _ok(_alembic(url, "upgrade", "head"))
    _exec(engine, "UPDATE alembic_version SET version_num = '9999'")
    env = {**os.environ, "DATABASE_URL": url, "JWT_SECRET": "test", "PYTHONUTF8": "1"}
    r = subprocess.run([sys.executable, "-c", "from services.schema import upgrade_to_head; upgrade_to_head()"],
                       cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    _ok(r)


def test_init_admin_建立的管理員有所屬組織(pg):
    engine, url = pg
    env = {**os.environ, "DATABASE_URL": url, "JWT_SECRET": "test", "PYTHONUTF8": "1"}
    _ok(subprocess.run([sys.executable, "init_admin.py"], cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8"))
    with engine.connect() as c:
        assert c.execute(text("SELECT o.tier FROM users u JOIN organizations o ON o.id = u.org_id "
                              "WHERE u.role = 'symotus_admin'")).scalar() == "admin"
