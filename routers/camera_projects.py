"""相機專案與排程總覽。"""
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from models import User
from permissions.scope import platform_camera_token
from role_policies import role_allows
from services import camera_backend
from services.billing_v2 import locked_camera_ids

router = APIRouter(prefix="/cameras", tags=["cameras"])


@router.get("/timer-status")
async def get_timer_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取得所有相機定時開關機倒數狀態"""
    allowed_ids = await run_in_threadpool(camera_backend.get_allowed_camera_ids, current_user, db)
    cam_token = await platform_camera_token(db)   # 下方依 allowed_ids 過濾
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/cameras/timer-status",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
    if resp.status_code == 200:
        data = resp.json()
        if allowed_ids is not None and not (
                isinstance(data, dict) and isinstance(data.get("cameras"), list)):
            return {"cameras": [], "total": 0}   # fail-closed：形狀不符不透傳平台全量
        if allowed_ids is not None:
            allowed_set = set(allowed_ids) - await run_in_threadpool(locked_camera_ids, db)
            data["cameras"] = [c for c in data["cameras"] if c.get("camera_id") in allowed_set]
            data["total"] = len(data["cameras"])
        return data
    return {"timers": []}


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not await run_in_threadpool(role_allows, db, "project.delete", current_user):
        raise HTTPException(403, "沒有刪除專案的權限")
    cam_token = await platform_camera_token(db)
    allowed_ids = await run_in_threadpool(camera_backend.get_allowed_camera_ids, current_user, db)
    if allowed_ids is not None:
        # 歸屬檢查：專案內至少一台相機看得到才准刪；查不到專案內容一律保守 403
        pmap = await camera_backend._admin_camera_project_map(cam_token)
        if not (pmap.get(project_id, set()) & set(allowed_ids)):
            raise HTTPException(403, "此專案不在你的相機授權範圍")
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.delete(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/projects/{project_id}",
            headers={"Authorization": f"Bearer {cam_token}"},
        )
        try:
            return JSONResponse(status_code=resp.status_code, content=resp.json() if resp.content else {})
        except Exception:
            return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})

# ── Projects proxy ─────────────────────────────────────────────────────────────

@router.get("/projects")
async def list_projects(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    allowed_ids = await run_in_threadpool(camera_backend.get_allowed_camera_ids, current_user, db)
    cam_token = await platform_camera_token(db)   # 下方依 allowed_ids 過濾
    async with httpx.AsyncClient(timeout=15) as client:
        # CB 的 /api/projects 預設 limit=20（最大 100），平台 token 看到全平台專案，
        # 過濾前必須抓完整，否則使用者的專案會被截掉。skip 迴圈抓到 total，最多 50 頁。
        projects: list = []
        for _ in range(50):
            resp = await client.get(
                f"{camera_backend.CAMERA_BACKEND_URL}/api/projects",
                headers={"Authorization": f"Bearer {cam_token}"},
                params={"skip": len(projects), "limit": 100},
            )
            page = resp.json() if resp.status_code == 200 else None
            if not (isinstance(page, dict) and isinstance(page.get("projects"), list)):
                return {"projects": [], "total": 0}   # fail-closed：失敗或形狀不符不透傳
            projects.extend(page["projects"])
            total = page.get("total")
            if not page["projects"] or (isinstance(total, int) and len(projects) >= total):
                break
    if allowed_ids is not None:
        # ProjectResponse 不含相機清單，反查 project→camera 後只留「至少一台相機看得到」的專案
        pmap = await camera_backend._admin_camera_project_map(cam_token)
        allowed_set = set(allowed_ids)
        projects = [p for p in projects if pmap.get(p.get("id"), set()) & allowed_set]
    return {"projects": projects, "total": len(projects)}


@router.post("/projects")
async def create_project(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not await run_in_threadpool(role_allows, db, "project.create", current_user):
        raise HTTPException(403, "沒有建立專案的權限")
    cam_token = await platform_camera_token(db)
    body = await request.body()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            f"{camera_backend.CAMERA_BACKEND_URL}/api/projects",
            headers={"Authorization": f"Bearer {cam_token}", "Content-Type": "application/json"},
            content=body,
        )
        try:
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception:
            return JSONResponse(status_code=resp.status_code, content={"detail": resp.text})
