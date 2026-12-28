"""功能鍵（account.create 之類）的說明與檢查入口。

判斷本身在 permissions/role_keys.py（依組織層級與職務）。資料表 role_policies 已退場（子專案 5），
不再讀寫；鍵名保留是因為前端與各端點仍用它們表達「能不能做某件事」。
"""
from typing import Callable

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from models import User
from permissions.role_keys import ROLE_KEYS, role_key_allows

ADMIN_ROLE = "symotus_admin"

DESCRIPTIONS = {
    "camera.create": "新增／配對相機",
    "project.create": "建立專案",
    "project.delete": "刪除專案",
    "camera.delete.own": "刪除自己負責的相機",
    "camera.share.own": "分享自己負責的相機",
    "account.invite": "發帳號邀請連結",
    "account.invite_reseller": "發 reseller 邀請",
    "account.create": "直接建立帳號",
    "account.grant_access": "授權相機給客戶",
    "invitation.revoke_any": "撤銷他人發的邀請",
    "jobs.view_all": "看全部縮時任務",
    "support.grant": "開技術支援授權給管理員",
}


def role_allows(db: Session, feature_key: str, user: User) -> bool:
    """user 能否做 feature_key。目錄沒有的鍵一律 False。"""
    return role_key_allows(db, feature_key, user)


def require_feature(feature_key: str, *, admin_allowed: bool = True) -> Callable:
    """FastAPI dependency。不允許 → 403，訊息帶功能說明。
    admin_allowed=False：二房東專屬端點（POST /users、/support/grants），平台帳號也回 403。"""
    def checker(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
        if (not admin_allowed and current_user.role == ADMIN_ROLE) or not role_allows(db, feature_key, current_user):
            raise HTTPException(403, f"你的職務沒有「{DESCRIPTIONS.get(feature_key, feature_key)}」的權限")
        return current_user
    checker.admin_allowed = admin_allowed
    return checker


def allowed_keys(db: Session, user: User) -> list[str]:
    return [k for k in ROLE_KEYS if role_allows(db, k, user)]
