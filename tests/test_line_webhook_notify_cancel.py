"""「取消相機通知」要對這支 LINE 綁定的所有 Symotus 帳號生效。

推播是送給所有綁定帳號的聯集：只關掉作用中的那個帳號，其餘帳號下次開機還是會推，
跟「已取消」的回覆矛盾。相機編號是使用者在聊天室打的字，所以只改既有的開關，不替任何人新增資料。
"""
from models import CameraGrant, CameraNotifyPref, GuestGrant, User, UserLineAccount
from routers.line_webhook import _silence_camera_for_all_bound_accounts
from services.notify_prefs import set_pref


def _bind(db, name, line_uid, active=False, role="end_user"):
    u = User(username=name, email=f"{name}@x.com", hashed_password="h", role=role)
    db.add(u); db.flush()
    db.add(UserLineAccount(user_id=u.id, line_user_id=line_uid, is_active=active))
    db.commit()
    return u


def _on(db, cam):
    db.expire_all()
    return {p.user_id: p.enabled for p in db.query(CameraNotifyPref).filter_by(camera_id=cam)}


def test_silences_every_account_bound_to_the_line(db):
    p = _bind(db, "cancel-p", "U-cancel", active=True)
    w = _bind(db, "cancel-w", "U-cancel")
    for u in (p, w):
        set_pref(db, u.id, 7, True)
    set_pref(db, p.id, 8, True); db.commit()
    _silence_camera_for_all_bound_accounts(db, "U-cancel", 7); db.commit()
    assert _on(db, 7) == {p.id: False, w.id: False}
    assert _on(db, 8) == {p.id: True}                    # 別台相機不受影響


def test_only_touches_accounts_bound_to_this_line(db):
    a, c = _bind(db, "iso-a", "U-iso-1"), _bind(db, "iso-c", "U-iso-2")
    for u in (a, c):
        set_pref(db, u.id, 11, True)
    db.commit()
    _silence_camera_for_all_bound_accounts(db, "U-iso-1", 11); db.commit()
    assert _on(db, 11) == {a.id: False, c.id: True}


def test_arbitrary_camera_id_creates_nothing(db):
    """2026-12-02 的漏洞：對任意相機編號傳「取消通知」，不能因此多出任何授權或開關。"""
    for role in ("end_user", "reseller", "symotus_admin"):
        _bind(db, f"mint-{role}", f"U-mint-{role}", active=True, role=role)
        _silence_camera_for_all_bound_accounts(db, f"U-mint-{role}", 4242); db.commit()
    assert _on(db, 4242) == {}
    assert db.query(CameraGrant).count() == 0 and db.query(GuestGrant).count() == 0
