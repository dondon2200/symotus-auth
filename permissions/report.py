"""搬遷前後每個帳號看得到的相機對照（規格 §5、§9）。

舊規則：非 admin 看得到 camera_access 裡自己的列（routers/cameras.py get_allowed_camera_ids）。
新規則：permissions.engine.visible_camera_ids。只列出有差異的帳號。
"""
from sqlalchemy.orm import Session

from models import CameraAccess, User
from permissions.engine import visible_camera_ids


def visibility_report(db: Session) -> list:
    rows = []
    for u in db.query(User).filter(User.is_active.is_(True)).order_by(User.id).all():
        if u.role == "symotus_admin":
            continue
        legacy = {a.camera_id for a in db.query(CameraAccess).filter(CameraAccess.user_id == u.id).all()}
        new = visible_camera_ids(db, u)
        new = set() if new is None else new
        if legacy != new:
            rows.append({"user_id": u.id, "username": u.username, "role": u.role,
                         "missing": sorted(legacy - new), "extra": sorted(new - legacy)})
    return rows
