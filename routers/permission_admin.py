"""組織制權限的維護端點。限 symotus_admin。"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from audit import log_action
from auth import require_role
from database import get_db
from models import CameraGrant, CameraOwnership, GuestGrant, User
from permissions import scope
from permissions.writes import purge_camera

router = APIRouter(prefix="/admin/permissions", tags=["permissions"])
ADMIN = require_role("symotus_admin")


@router.post("/purge-deleted-cameras")
async def purge_deleted_cameras(dry_run: bool = True, db: Session = Depends(get_db),
                                user: User = Depends(ADMIN)):
    """清掉指向「Camera Backend 已不存在的相機」的歸屬、授權、訪客與通知開關。

    相機若不是經由 auth 刪除（直接在 Camera Backend 刪），auth 這邊不會知道，資料就會殘留。
    預設 dry_run 只回報；取不到相機清單或清單是空的一律不動（避免後端異常時整批誤刪）。"""
    cams = await scope._fetch_camera_list()
    if not cams:
        raise HTTPException(502, "取不到 Camera Backend 的相機清單，未做任何變更")
    live = {int(c["id"]) for c in cams if c.get("id") is not None}

    def purge():
        known = {r.camera_id for r in db.query(CameraOwnership.camera_id)}
        known |= {r.camera_id for r in db.query(CameraGrant.camera_id).filter(CameraGrant.revoked_at.is_(None))}
        known |= {r.camera_id for r in db.query(GuestGrant.camera_id).filter(GuestGrant.revoked_at.is_(None))}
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

    return await run_in_threadpool(purge)
