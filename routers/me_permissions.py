"""GET /me/permissions：前端單一權限 hook 的資料來源（規格 §7.1）。三種模式都用新規則計算。"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

import permissions.settings as perm_settings
from auth import get_current_user
from database import get_db
from models import OrgJobRole, User
from permissions.catalog import CAMERA_ACTIONS
from permissions.engine import can, can_org, check_user_and_org, member_actions
from permissions.role_keys import ROLE_KEYS, role_key_allows

router = APIRouter(tags=["permissions"])
MAX_CAMERAS = 200


def _parse_ids(camera_id: Optional[int], camera_ids: Optional[str]) -> list[int]:
    ids = [camera_id] if camera_id is not None else []
    if camera_ids:
        try:
            ids += [int(x) for x in camera_ids.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(422, "camera_ids 必須是逗號分隔的整數")
    ids = list(dict.fromkeys(ids))
    if len(ids) > MAX_CAMERAS:
        raise HTTPException(422, f"一次最多查 {MAX_CAMERAS} 台")
    return ids


@router.get("/me/permissions")
def my_permissions(camera_id: Optional[int] = Query(None), camera_ids: Optional[str] = Query(None),
                   db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    ids = _parse_ids(camera_id, camera_ids)
    org, problem = check_user_and_org(db, current_user)
    has_org = not problem and org is not None
    acts = (member_actions(db, current_user, org) or frozenset()) if has_org else frozenset()
    role = db.get(OrgJobRole, current_user.job_role_id) if has_org and current_user.job_role_id else None
    body = {
        "engine_mode": perm_settings.get_engine_mode(),
        "org": {"id": org.id, "tier": org.tier, "job_role": current_user.job_role,
                "job_role_id": role.id if role else None,
                "job_role_name": role.name if role else None} if has_org else None,
        # pair／members／billing 不需要目標就能判斷；grant 需要相機與目標組織，這裡只回答「職務有沒有 grant」
        "org_actions": ([a for a in ("pair", "members", "billing") if can_org(db, current_user, a).allowed]
                        + [a for a in ("grant", "roles") if a in acts]) if has_org else [],
        "role_keys": [k for k in ROLE_KEYS if role_key_allows(db, k, current_user)],
    }
    if ids:
        cams = {}
        for cid in ids:
            allowed = [a for a in CAMERA_ACTIONS if can(db, current_user, a, cid).allowed]
            if allowed:
                cams[str(cid)] = {"relation": can(db, current_user, "view", cid).relation,
                                  "actions": allowed}
        body["cameras"] = cams
    return body
