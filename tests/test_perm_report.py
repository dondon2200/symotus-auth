"""搬遷前後可見相機對照（規格 §5 執行順序 1、§9 驗收）。"""
import os
import pathlib
import subprocess
import sys

import pytest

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
