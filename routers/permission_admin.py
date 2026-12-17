"""組織制權限的管理 API（子專案 2）：模式開關、差異清單、手動同步、可見相機對照。限 symotus_admin。"""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from audit import log_action
from auth import require_role
from database import get_db
from models import CameraAccess, CameraGrant, CameraOwnership, GuestGrant, PermissionDiff, PermissionSetting, User
from permissions import settings as perm_settings
from permissions.report import visibility_report
from permissions.sync import reconcile
from permissions.writes import purge_camera

router = APIRouter(prefix="/admin/permissions", tags=["permissions"])
ADMIN = require_role("symotus_admin")


class EngineBody(BaseModel):
    mode: str


@router.get("/engine")
def get_engine(db: Session = Depends(get_db), _: User = Depends(ADMIN)):
    row = db.get(PermissionSetting, perm_settings.ENGINE_KEY)
    by = db.get(User, row.updated_by) if row is not None and row.updated_by else None
    return {"mode": perm_settings.get_engine_mode(), "modes": list(perm_settings.ENGINE_MODES),
            "updated_at": row.updated_at.isoformat() if row is not None and row.updated_at else None,
            "updated_by": row.updated_by if row is not None else None,
            "updated_by_name": by.username if by is not None else None}


@router.put("/engine")
def put_engine(body: EngineBody, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    try:
        perm_settings.set_engine_mode(db, body.mode, by=user.id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    log_action(db, user, "permission.engine", "permission_settings", None, f"mode={body.mode}")
    db.commit()
    return {"mode": body.mode}


_KIND_FILTER = {
    "looser": (PermissionDiff.legacy_result == "deny", PermissionDiff.new_result == "allow"),
    "stricter": (PermissionDiff.legacy_result == "allow", PermissionDiff.new_result == "deny"),
    "error": (PermissionDiff.new_result == "error",),
}


@router.get("/diffs")
def list_diffs(kind: Literal["looser", "stricter", "error"] = "looser",
               limit: int = Query(200, ge=1, le=1000),
               db: Session = Depends(get_db), _: User = Depends(ADMIN)):
    rows = (db.query(PermissionDiff).filter(*_KIND_FILTER[kind])
            .order_by(PermissionDiff.last_seen_at.desc(), PermissionDiff.id.desc()).limit(limit).all())
    return [{"id": r.id, "user_id": r.user_id, "camera_id": r.camera_id, "action": r.action,
             "path": r.path, "legacy_result": r.legacy_result, "new_result": r.new_result,
             "reason": r.reason, "hits": r.hits,
             "first_seen_at": r.first_seen_at.isoformat() if r.first_seen_at else None,
             "last_seen_at": r.last_seen_at.isoformat() if r.last_seen_at else None} for r in rows]


@router.post("/sync")
def run_sync(dry_run: bool = True, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    report = reconcile(db, dry_run=dry_run)
    if any(c.kind == "sync_in_progress" for c in report.conflicts):
        raise HTTPException(409, "另一個同步正在執行，請稍後再試")
    if not dry_run:
        log_action(db, user, "permission.sync", "organizations", None,
                   f"orgs={report.orgs_created} grants+={report.grants_added} conflicts={len(report.conflicts)}")
        db.commit()
    return report.as_dict()


@router.get("/visibility")
def get_visibility(db: Session = Depends(get_db), _: User = Depends(ADMIN)):
    return visibility_report(db)


@router.post("/purge-deleted-cameras")
async def purge_deleted_cameras(dry_run: bool = True, db: Session = Depends(get_db),
                                user: User = Depends(ADMIN)):
    """清掉指向「Camera Backend 已不存在的相機」的歸屬、授權、訪客與 camera_access。

    相機若不是經由 auth 刪除（直接在 Camera Backend 刪），auth 這邊不會知道，資料就會殘留。
    預設 dry_run 只回報；取不到相機清單或清單是空的一律不動（避免後端異常時整批誤刪）。"""
    from permissions import scope   # 延後匯入，避免循環
    cams = await scope._fetch_camera_list()
    if not cams:
        raise HTTPException(502, "取不到 Camera Backend 的相機清單，未做任何變更")
    live = {int(c["id"]) for c in cams if c.get("id") is not None}
    known = {r.camera_id for r in db.query(CameraOwnership.camera_id)}
    known |= {r.camera_id for r in db.query(CameraGrant.camera_id).filter(CameraGrant.revoked_at.is_(None))}
    known |= {r.camera_id for r in db.query(GuestGrant.camera_id).filter(GuestGrant.revoked_at.is_(None))}
    known |= {r.camera_id for r in db.query(CameraAccess.camera_id)}
    orphans = sorted(known - live)
    purged = [purge_camera(db, cid) for cid in orphans]
    if dry_run:
        db.rollback()
    else:
        if purged:
            log_action(db, user, "permission.purge_deleted_cameras", "camera", None,
                       f"cameras={','.join(str(c) for c in orphans)}")
        db.commit()
    return {"dry_run": dry_run, "live_count": len(live), "purged": purged}
