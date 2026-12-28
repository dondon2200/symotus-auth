"""GET /role-policies/me：目前登入者能做哪些功能鍵，前端藏按鈕用；安全判斷仍在各端點。"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from models import User
from role_policies import allowed_keys

router = APIRouter(tags=["role_policies"])


@router.get("/role-policies/me")
def my_role_policies(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return {"role": current_user.role, "allowed": allowed_keys(db, current_user)}
