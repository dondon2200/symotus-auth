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
    """讀人工指定歸屬的 CSV；格式有問題一律 raise ValueError（訊息含行號）。"""
    out = {}
    # utf-8-sig：Excel 另存的 CSV 會帶 BOM
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if "camera_id" not in (reader.fieldnames or []):
            raise ValueError("owners.csv 缺少 camera_id 欄位")
        for row in reader:
            if all(not (v or "").strip() for v in row.values() if not isinstance(v, list)):
                continue  # 整列空白（Excel 常多出來）
            raw = (row.get("camera_id") or "").strip()
            if not raw.isdigit() or int(raw) <= 0:
                raise ValueError(f"owners.csv 第 {reader.line_num} 行：camera_id 不是正整數（{raw!r}）")
            cid = int(raw)
            if cid in out:
                raise ValueError(f"owners.csv 第 {reader.line_num} 行：camera_id {cid} 重複")
            name = (row.get("reseller_username") or "").strip()
            out[cid] = None if name == "" or name.lower() == "direct" else name
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="組織制搬遷：預設 dry-run，加 --apply 才寫入")
    ap.add_argument("--apply", action="store_true", help="實際寫入（預設只產報表）")
    ap.add_argument("--overrides", help="人工指定相機歸屬的 CSV（camera_id,reseller_username）")
    ap.add_argument("--out", default="org-migration-report", help="報表輸出目錄")
    args = ap.parse_args(argv)

    from database import SessionLocal
    from permissions.report import visibility_report
    # 刻意用私有的 _reconcile：公開的 reconcile 會自己 commit／rollback，
    # 對照表就看不到搬遷後的狀態；這裡要同一個交易內先比對再決定 commit 或 rollback
    from permissions.sync import CONFLICT_KINDS, SyncReport, _reconcile

    try:
        overrides = _load_overrides(args.overrides) if args.overrides else None
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    # 同步與對照表在同一個交易裡做：dry-run 時對照表看得到「搬遷後」的狀態，最後再 rollback
    with SessionLocal() as db:
        report = SyncReport()
        try:
            _reconcile(db, report, overrides or {})
            diff = visibility_report(db)
            if any(c.kind == "sync_in_progress" for c in report.conflicts):
                db.rollback()
                print("另一個同步正在執行，本次未寫入任何資料", file=sys.stderr)
                return 3
            if args.apply:
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
            raise

    # 先印摘要再寫 CSV：--apply 已 commit，之後若寫檔失敗，不能被誤認成搬遷失敗
    summary = {k: v for k, v in report.as_dict().items() if k != "conflicts"}
    summary["conflicts"] = len(report.conflicts)
    summary["visibility_diff_users"] = len(diff)
    summary["mode"] = "apply" if args.apply else "dry-run"
    print(json.dumps(summary, ensure_ascii=False, indent=2))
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

    print(f"報表：{out.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
