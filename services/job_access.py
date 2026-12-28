"""縮時任務的可見範圍與擁有者顯示名稱（相機任務與 Google Drive 任務共用）。"""
import secrets
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from models import TimelapsJob, User
from permissions.engine import can as perm_can
from permissions.scope import allowed_camera_ids
from role_policies import role_allows



def _can_view_all(current_user: User, db: Session) -> bool:
    """能讀全部任務的人：平台成員，或帳號旗標 jobs_view_all（對應表見 permissions/role_keys）。"""
    return role_allows(db, "jobs.view_all", current_user)


def _shared_camera_ids(current_user: User, db: Session) -> list[int]:
    """這個人看得到、而且能下載影片的相機（鎖機、職務、授權等級一併計入）。

    2026-11-30（R-018）：任務頁以相機為中心，客戶每月要拿影片做報告，但影片是二房東或平台做的，
    只看「誰建立」的話客戶永遠看不到。平台不限範圍，由 _can_view_all 處理，這裡回空。"""
    ids = allowed_camera_ids(db, current_user)
    return [c for c in ids or [] if perm_can(db, current_user, "download", c).allowed]


def _can_read_job(current_user: User, db: Session, job) -> bool:
    """單筆的讀取權（分享連結用）：看得到全部的人、建立者、或該相機的被分享者。"""
    if _can_view_all(current_user, db) or job.user_id == current_user.id:
        return True
    cam_id = getattr(job, "camera_id", None)
    return cam_id is not None and cam_id in _shared_camera_ids(current_user, db)


def _scope_for_read(query, model, current_user: User):
    """讀路徑（列表／單筆／分享）的可見範圍：admin 或 jobs_view_all 看全部；其他人看自己建立的，
    加上自己有權限的相機上、別人做的影片（只有相機任務有 camera_id，Google Drive 任務維持只看自己的）。
    改、刪、續傳不走這裡——用 _scope_to_user，讀得到不代表能動。"""
    db = query.session
    if _can_view_all(current_user, db):
        return query
    if model is TimelapsJob:
        cam_ids = _shared_camera_ids(current_user, db)
        if cam_ids:
            return query.filter(or_(model.user_id == current_user.id, model.camera_id.in_(cam_ids)))
    return query.filter(model.user_id == current_user.id)


def _scope_to_user(query, model, current_user: User):
    """任務「寫入」範圍：symotus_admin 可動所有人的任務，其他角色只能動自己的。
    讀路徑請用 _scope_for_read（多認 jobs_view_all 旗標）。

    2026-10-14 前每支端點都寫死 `model.user_id == current_user.id`，管理員彼此看
    不到對方建立的縮時任務（jimmy_admin 看不到 Super Admin 的 52 筆 Google Drive
    任務）。管理員本來就能操作全部相機（routers/cameras.py 的 symotus_admin 分支），
    任務也比照辦理；讀、改、刪都走這個 helper，不要再各自手寫過濾條件。
    """
    if current_user.role == "symotus_admin":
        return query
    return query.filter(model.user_id == current_user.id)


def _owner_names(db: Session, user_ids: set[int]) -> dict[int, str]:
    """user_id → 顯示名稱（full_name 優先，否則 username）。一次查完，不逐列打 DB。"""
    if not user_ids:
        return {}
    rows = db.query(User.id, User.username, User.full_name).filter(User.id.in_(user_ids)).all()
    return {r.id: (r.full_name or r.username or "") for r in rows}


def _attach_owner_names(db: Session, jobs: list) -> None:
    names = _owner_names(db, {j.user_id for j in jobs})
    for j in jobs:
        j.owner_id = j.user_id
        j.owner_name = names.get(j.user_id)


def _secret_matches(given: Optional[str], expected: Optional[str]) -> bool:
    """固定時間比對；任一邊是空的都不算相符。"""
    return bool(given) and bool(expected) and secrets.compare_digest(given.encode(), expected.encode())
