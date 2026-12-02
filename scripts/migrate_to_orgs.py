"""組織制搬遷（子專案 2）：把舊的 users／camera_access 同步到組織、歸屬與授權表。

規格：symotus-frontend docs/superpowers/specs/2026-12-02-org-permission-model-design.md §5

用法（在 auth-service 容器內）：
    python scripts/migrate_to_orgs.py --out /tmp/org-report                 # dry-run：只產報表，不寫入
    python scripts/migrate_to_orgs.py --overrides owners.csv --out /tmp/r   # dry-run，套用人工指定的歸屬
    python scripts/migrate_to_orgs.py --apply --overrides owners.csv        # 實際寫入

owners.csv 欄位：camera_id,reseller_username（填 direct 表示 admin 直營）
輸出：conflicts.csv（要人工處理的情況）、visibility_diff.csv（搬遷前後可見相機不同的帳號）
"""
import argparse
import csv
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


def _load_overrides(path):
    out = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            name = (row.get("reseller_username") or "").strip()
            out[int(row["camera_id"])] = None if name in ("", "direct") else name
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="組織制搬遷：預設 dry-run，加 --apply 才寫入")
    ap.add_argument("--apply", action="store_true", help="實際寫入（預設只產報表）")
    ap.add_argument("--overrides", help="人工指定相機歸屬的 CSV（camera_id,reseller_username）")
    ap.add_argument("--out", default="org-migration-report", help="報表輸出目錄")
    args = ap.parse_args(argv)

    from database import SessionLocal
    from permissions.report import visibility_report
    from permissions.sync import CONFLICT_KINDS, SyncReport, _reconcile

    overrides = _load_overrides(args.overrides) if args.overrides else None
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    # 同步與對照表在同一個交易裡做：dry-run 時對照表看得到「搬遷後」的狀態，最後再 rollback
    with SessionLocal() as db:
        report = SyncReport()
        try:
            _reconcile(db, report, overrides or {})
            diff = visibility_report(db)
            if args.apply:
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
            raise

    with open(out / "conflicts.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["kind", "說明", "camera_id", "user_id", "detail"])
        for c in report.conflicts:
            w.writerow([c.kind, CONFLICT_KINDS.get(c.kind, ""), c.camera_id, c.user_id, c.detail])
    with open(out / "visibility_diff.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["user_id", "username", "role", "搬遷後看不到", "搬遷後多看到"])
        for row in diff:
            w.writerow([row["user_id"], row["username"], row["role"],
                        " ".join(map(str, row["missing"])), " ".join(map(str, row["extra"]))])

    summary = {k: v for k, v in report.as_dict().items() if k != "conflicts"}
    summary["conflicts"] = len(report.conflicts)
    summary["visibility_diff_users"] = len(diff)
    summary["mode"] = "apply" if args.apply else "dry-run"
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"報表：{out.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
