"""開機通知個人開關（camera_notify_prefs）的唯一讀寫入口。函式不 commit。"""
from sqlalchemy.orm import Session

from models import CameraNotifyPref


def _row(db: Session, user_id: int, camera_id: int):
    return db.query(CameraNotifyPref).filter(
        CameraNotifyPref.user_id == user_id, CameraNotifyPref.camera_id == int(camera_id)).first()


def set_pref(db: Session, user_id: int, camera_id: int, enabled: bool) -> None:
    row = _row(db, user_id, camera_id)
    if row is None:
        db.add(CameraNotifyPref(user_id=user_id, camera_id=int(camera_id), enabled=enabled))
    else:
        row.enabled = enabled
    db.flush()


def default_on(db: Session, user_id: int, camera_id: int) -> None:
    """剛取得相機的人預設會收到通知；自己關過的不改。"""
    if _row(db, user_id, camera_id) is None:
        set_pref(db, user_id, camera_id, True)


def is_enabled(db: Session, user_id: int, camera_id: int) -> bool:
    row = _row(db, user_id, camera_id)
    return row is not None and bool(row.enabled)


def prefs_of(db: Session, user_id: int) -> dict[int, bool]:
    return {r.camera_id: bool(r.enabled) for r in
            db.query(CameraNotifyPref).filter(CameraNotifyPref.user_id == user_id).all()}


def subscriber_ids(db: Session, camera_id: int) -> list[int]:
    """開著這台相機通知的帳號（還沒檢查看不看得到相機）。"""
    return [r.user_id for r in db.query(CameraNotifyPref).filter(
        CameraNotifyPref.camera_id == int(camera_id), CameraNotifyPref.enabled.is_(True))
        .order_by(CameraNotifyPref.user_id).all()]
