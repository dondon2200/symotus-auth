"""搬遷前後可見相機對照（規格 §5 執行順序 1、§9 驗收）。"""
import importlib.util
import os
import pathlib
import subprocess
import sys

import pytest

import database
import permissions.report
from models import Organization
from permissions.report import visibility_report
from permissions.sync import reconcile
from tests.perm_helpers import make_factory, add_user, add_access


@pytest.fixture()
def s():
    session = make_factory()()
    yield session
    session.close()


def test_clean_migration_has_no_differences(s):
    admin = add_user(s, 1, "symotus_admin")
    r1 = add_user(s, 2, "reseller")
    eu = add_user(s, 3, "end_user", reseller_id=r1.id)
    guest = add_user(s, 4, "end_user")
    add_access(s, 10, r1, r1.id)
    add_access(s, 10, eu, r1.id, "photos_stream")
    add_access(s, 11, eu, admin.id)
    add_access(s, 10, guest, r1.id, "full", invitation_id=9)
    reconcile(s)
    assert visibility_report(s) == []


def test_conflict_shows_as_missing(s):
    r1 = add_user(s, 2, "reseller")
    r2 = add_user(s, 3, "reseller")
    add_access(s, 10, r1, r1.id)
    add_access(s, 10, r2, r2.id)             # multiple_owners → 不寫歸屬
    reconcile(s)
    rows = {row["user_id"]: row for row in visibility_report(s)}
    assert rows[r1.id]["missing"] == [10] and rows[r2.id]["missing"] == [10]


def test_cli_help_runs():
    root = pathlib.Path(__file__).resolve().parent.parent
    out = subprocess.run([sys.executable, str(root / "scripts" / "migrate_to_orgs.py"), "--help"],
                         capture_output=True, text=True, cwd=root,
                         env=dict(os.environ, DATABASE_URL="sqlite://", JWT_SECRET="x"))
    assert out.returncode == 0 and "--apply" in out.stdout


def _load_cli():
    path = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "migrate_to_orgs.py"
    spec = importlib.util.spec_from_file_location("migrate_to_orgs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cli = _load_cli()


def _csv(tmp_path, text, name="owners.csv"):
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    return str(p)


def test_overrides_accept_bom_and_blank_rows_and_direct(tmp_path):
    p = _csv(tmp_path, "\ufeffcamera_id,reseller_username\r\n10, bob \r\n,\r\n11, DIRECT \r\n12,\r\n")
    assert cli._load_overrides(p) == {10: "bob", 11: None, 12: None}


def test_overrides_non_numeric_id_reports_line(tmp_path):
    p = _csv(tmp_path, "camera_id,reseller_username\n10,bob\nabc,bob\n")
    with pytest.raises(ValueError, match="第 3 行"):
        cli._load_overrides(p)


def test_overrides_non_positive_id_rejected(tmp_path):
    p = _csv(tmp_path, "camera_id,reseller_username\n0,bob\n")
    with pytest.raises(ValueError, match="正整數"):
        cli._load_overrides(p)


def test_overrides_duplicate_id_rejected(tmp_path):
    p = _csv(tmp_path, "camera_id,reseller_username\n10,bob\n10,amy\n")
    with pytest.raises(ValueError, match="重複"):
        cli._load_overrides(p)


def test_overrides_missing_header_rejected(tmp_path):
    p = _csv(tmp_path, "id,name\n10,bob\n")
    with pytest.raises(ValueError, match="缺少 camera_id 欄位"):
        cli._load_overrides(p)


def test_main_bad_overrides_returns_2(tmp_path):
    p = _csv(tmp_path, "camera_id,reseller_username\nabc,bob\n")
    assert cli.main(["--overrides", p, "--out", str(tmp_path)]) == 2


@pytest.fixture()
def cli_db(monkeypatch):
    factory = make_factory()
    monkeypatch.setattr(database, "SessionLocal", factory)
    with factory() as seed:
        add_user(seed, 1, "symotus_admin")
        r = add_user(seed, 2, "reseller")
        add_access(seed, 10, r, r.id)
    return factory


def _org_count(factory):
    with factory() as db:
        return db.query(Organization).count()


def test_main_dry_run_does_not_write(cli_db, tmp_path):
    assert cli.main(["--out", str(tmp_path / "a")]) == 0
    assert _org_count(cli_db) == 0
    assert (tmp_path / "a" / "visibility_diff.csv").exists()


def test_main_apply_writes_orgs(cli_db, tmp_path):
    assert cli.main(["--apply", "--out", str(tmp_path / "b")]) == 0
    assert _org_count(cli_db) == 2


def test_main_apply_rolls_back_on_error(cli_db, tmp_path, monkeypatch):
    def boom(db):
        raise RuntimeError("boom")
    monkeypatch.setattr(permissions.report, "visibility_report", boom)
    with pytest.raises(RuntimeError):
        cli.main(["--apply", "--out", str(tmp_path / "c")])
    assert _org_count(cli_db) == 0


def test_main_returns_3_when_sync_lock_held(cli_db, tmp_path, monkeypatch, capsys):
    import permissions.sync
    monkeypatch.setattr(permissions.sync, "_try_sync_lock", lambda db: False)
    out = tmp_path / "d"
    assert cli.main(["--apply", "--out", str(out)]) == 3
    assert _org_count(cli_db) == 0
    assert "另一個同步正在執行" in capsys.readouterr().err
    assert not (out / "conflicts.csv").exists()
