from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session
from database import get_db
from models import CameraGrant, CameraOwnership, GuestGrant, User
from schemas import UserResponse, UserUpdate, ResellerUserCreate
from auth import hash_password
from audit import log_action
from permissions.writes import ensure_org, revoke_grant, revoke_guest
from role_policies import require_feature

router = APIRouter(prefix="/reseller", tags=["reseller"])

# 不掛 /reseller 前綴：spec 要求 POST /users（根路徑），另建一個 router 由
# main.py 單獨掛載，避免 prefix 混進去變成 /reseller/users。
users_router = APIRouter(tags=["users"])


@users_router.post("/users", response_model=UserResponse, status_code=201)
def reseller_create_user(
    body: ResellerUserCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature("account.create", admin_allowed=False)),
):
    """直接建 end_user（角色政策 account.create，預設 reseller）。admin 走 /admin/users；
    這裡仍強制 role=end_user 並綁到呼叫者。role/reseller_id 一律強制，schema 本身也不收
    這兩個欄位，body 夾帶什麼都不影響結果。"""
    if db.query(User).filter(User.username == body.username).first():
        raise HTTPException(status_code=409, detail="username 已存在")
    email = (body.email or "").strip().casefold()
    if db.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(status_code=409, detail="email 已存在")
    # email 統一存小寫，登入以大小寫不敏感比對
    user = User(
        username=body.username,
        email=email,
        full_name=body.full_name,
        hashed_password=hash_password(body.password),
        role="end_user",
        is_active=True,
        reseller_id=current_user.id,
        created_by=current_user.id,
    )
    db.add(user)
    db.flush()
    ensure_org(db, user)
    log_action(db, current_user, "user.create", "user", user.id, "role=end_user")
    db.commit()
    db.refresh(user)
    return user

@router.get("/users", response_model=list[UserResponse])
def list_end_users(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature("account.create"))
):
    return db.query(User).filter(
        User.reseller_id == current_user.id,
        User.role == "end_user"
    ).all()

@router.put("/users/{user_id}", response_model=UserResponse)
def update_end_user(
    user_id: int,
    body: UserUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature("account.create"))
):
    user = db.query(User).filter(
        User.id == user_id,
        User.reseller_id == current_user.id
    ).first()
    if not user:
        raise HTTPException(404, "使用者不存在")
    if body.is_active is not None:
        user.is_active = body.is_active
    if body.full_name is not None:
        user.full_name = body.full_name
    db.commit(); db.refresh(user)
    return user

@router.delete("/users/{user_id}")
def remove_end_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_feature("account.create"))
):
    user = db.query(User).filter(
        User.id == user_id,
        User.reseller_id == current_user.id
    ).first()
    if not user:
        raise HTTPException(404, "使用者不存在")
    # 解除綁定而不是刪除帳號
    user.reseller_id = None; user.is_active = False
    _revoke_granted_by(db, current_user.org_id, user)
    log_action(db, current_user, "user.remove", "user", user.id, f"reseller_org={current_user.org_id}")
    db.commit()
    return {"message": "使用者已移除"}


def _revoke_granted_by(db: Session, reseller_org_id: int | None, user: User) -> None:
    """收回這個二房東給 user 的相機：他名下相機的訪客授權，以及（組織只剩這個人時）發給該組織的授權。"""
    if reseller_org_id is None:
        return
    owned = [o.camera_id for o in db.query(CameraOwnership).filter(
        CameraOwnership.reseller_org_id == reseller_org_id).all()]
    for g in db.query(GuestGrant).filter(GuestGrant.user_id == user.id, GuestGrant.revoked_at.is_(None),
                                         GuestGrant.camera_id.in_(owned or [0])).all():
        revoke_guest(db, g, "user_removed")
    if user.org_id is None or db.query(User).filter(
            User.org_id == user.org_id, User.id != user.id, User.is_active.is_(True)).first():
        return
    for g in db.query(CameraGrant).filter(CameraGrant.org_id == user.org_id, CameraGrant.revoked_at.is_(None),
                                          CameraGrant.granted_by_org_id == reseller_org_id).all():
        revoke_grant(db, g, "user_removed")
