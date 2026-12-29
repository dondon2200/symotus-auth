from fastapi import APIRouter, Depends, HTTPException, Header, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from typing import Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
import httpx, logging, secrets, time

from database import get_db
from models import User, RefreshToken, InviteToken, UserLineAccount, LineBindCode
from schemas import LoginRequest, TokenResponse, RefreshRequest, OAuthCallbackRequest
from auth import (hash_password, verify_password, create_access_token,
                  create_refresh_token, decode_token, get_current_user,
                  to_backend_role)
from config import settings
from audit import log_action
from permissions.catalog import TIER_LEGACY_ROLE
from permissions.writes import InvariantError, ensure_org, grant_to_user
from share_guard import shareable_level

logger = logging.getLogger(__name__)


CAMERA_BACKEND_URL = "https://user.symotus.com"
import os
CAMERA_SERVICE_KEY = os.environ.get("CAMERA_SERVICE_KEY", "")

# ── Host gate ──────────────────────────────────────────────────────────────
ADMIN_HOSTS = {"admin.symotus.com"}

def _get_host(request: Request) -> str:
    return (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or ""
    ).split(":")[0].lower()

def _check_admin_host(host: str, role: str):
    """admin.symotus.com 入口僅限 symotus_admin；否則 403。"""
    if host in ADMIN_HOSTS and role != "symotus_admin":
        raise HTTPException(status_code=403, detail="此入口僅限管理員登入")
# ───────────────────────────────────────────────────────────────────────────

async def get_camera_token(user_id: int, email: str, role: str, camera_email: Optional[str] = None) -> dict:
    """向 Camera Backend 換取 camera token"""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            actual_email = camera_email or email
            resp = await client.post(
                f"{CAMERA_BACKEND_URL}/internal/auth/token",
                headers={"x-service-key": CAMERA_SERVICE_KEY},
                json={"user_id": user_id, "email": actual_email, "role": to_backend_role(role)},
            )
            if resp.status_code != 200:
                logger.warning("Camera Backend 換 token 失敗：HTTP %s", resp.status_code)
            if resp.status_code == 200:
                return resp.json()
    except Exception as e:
        logger.warning("Camera Backend 換 token 失敗：%s", e)
    return {}

router = APIRouter(prefix="/auth", tags=["auth"])


# F-7：OAuth 登入完成後不把 token 放 URL，改以一次性短效 code 交換（單一 auth 容器，記憶體即可）
_login_handoff: dict = {}   # code -> (bundle: dict, expires_at: float)
_HANDOFF_TTL = 120          # 秒

def _store_login_handoff(bundle: dict) -> str:
    now = time.time()
    for k in [k for k, (_, exp) in list(_login_handoff.items()) if exp < now]:
        _login_handoff.pop(k, None)
    code = secrets.token_urlsafe(24)
    _login_handoff[code] = (bundle, now + _HANDOFF_TTL)
    return code


# F-8：記憶體限流（實作與用戶端 IP 判定見 services/rate_limit.py；這裡保留舊名給其他 router 匯入）
from services.rate_limit import rate_limit as _rate_limit, _rl_buckets  # noqa: E402,F401


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, request: Request, db: Session = Depends(get_db)):
    _rate_limit(request, "login", 10)

    def sign_in():
        # username 精確比對維持原樣；email 改大小寫不敏感——pydantic EmailStr 建帳時已把
        # 網域部分小寫化，帳號建立端（routers/invitations.py）也統一存小寫 email，若登入仍
        # 精確比對，使用者用非儲存大小寫輸入 email 會查無此人。body.username 防護 None/空白。
        username_input = body.username or ""
        user = db.query(User).filter(
            (User.username == username_input)
            | (func.lower(User.email) == username_input.strip().casefold())
        ).first()
        if not user or not user.hashed_password or not verify_password(body.password, user.hashed_password):
            raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
        if not user.is_active:
            raise HTTPException(status_code=403, detail="帳號已停用")

        # admin.symotus.com 入口僅限平台管理員
        _check_admin_host(_get_host(request), user.role)

        access_token = create_access_token(user, db)
        refresh = create_refresh_token()
        db.add(RefreshToken(user_id=user.id, token=refresh,
            expires_at=datetime.utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)))
        db.commit()
        return access_token, refresh, (user.id, user.email, user.role, user.camera_email)

    access_token, refresh, who = await run_in_threadpool(sign_in)

    camera_tokens = await get_camera_token(*who)
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh,
        expires_in=settings.JWT_EXPIRE_MINUTES * 60,
        camera_access_token=camera_tokens.get("access_token"),
        camera_refresh_token=camera_tokens.get("refresh_token"),
    )

@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(body: RefreshRequest, db: Session = Depends(get_db)):
    def rotate():
        db_token = db.query(RefreshToken).filter(
            RefreshToken.token == body.refresh_token,
            RefreshToken.revoked == False,
            RefreshToken.expires_at > datetime.utcnow(),
        ).first()
        if not db_token:
            raise HTTPException(status_code=401, detail="Refresh token 無效或已過期")
        user = db.query(User).filter(User.id == db_token.user_id, User.is_active == True).first()
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        # 以條件式更新「搶下」這枚 token：同一枚同時送來多次，只有一個請求換得到新的
        claimed = db.query(RefreshToken).filter(
            RefreshToken.id == db_token.id, RefreshToken.revoked == False,  # noqa: E712
        ).update({"revoked": True}, synchronize_session=False)
        if claimed != 1:
            db.rollback()
            raise HTTPException(status_code=401, detail="Refresh token 無效或已過期")
        new_refresh = create_refresh_token()
        db.add(RefreshToken(user_id=user.id, token=new_refresh,
            expires_at=datetime.utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)))
        db.commit()
        return create_access_token(user, db), new_refresh, (user.id, user.email, user.role, user.camera_email)

    access_token, new_refresh, who = await run_in_threadpool(rotate)

    camera_tokens = await get_camera_token(*who)
    return TokenResponse(
        access_token=access_token,
        refresh_token=new_refresh,
        expires_in=settings.JWT_EXPIRE_MINUTES * 60,
        camera_access_token=camera_tokens.get("access_token"),
        camera_refresh_token=camera_tokens.get("refresh_token"),
    )

@router.post("/logout")
def logout(body: RefreshRequest, db: Session = Depends(get_db)):
    db_token = db.query(RefreshToken).filter(RefreshToken.token == body.refresh_token).first()
    if db_token:
        db_token.revoked = True
        db.commit()
    return {"message": "Logged out"}

def _me_payload(user: User) -> dict:
    """/auth/me 系列端點共用的使用者序列化。"""
    line_accounts = [
        {"id": a.id, "display_name": a.display_name,
         "picture_url": a.picture_url,
         "created_at": a.created_at.isoformat() if a.created_at else None}
        for a in user.line_accounts
    ]
    return {"id": user.id, "username": user.username,
            "email": user.email, "full_name": user.full_name,
            "role": user.role, "reseller_id": user.reseller_id,
            "is_active": user.is_active,
            "engineering_mode": bool(user.engineering_mode),
            "jobs_view_all": bool(user.jobs_view_all),
            "has_password": user.hashed_password is not None,
            "line_accounts": line_accounts,
            "line_linked": len(line_accounts) > 0,
            "created_at": user.created_at.isoformat() if user.created_at else None}


@router.get("/me")
def me(current_user: User = Depends(get_current_user)):
    return _me_payload(current_user)


class UpdateMeRequest(BaseModel):
    full_name: Optional[str] = None


@router.put("/me")
def update_me(body: UpdateMeRequest, db: Session = Depends(get_db),
              current_user: User = Depends(get_current_user)):
    """self-service 更新。刻意只收 full_name：username/email/role 不開放自助修改，
    且本端點不接受 user_id，結構上就不可能改到別人。

    PATCH 語意：body 完全未帶 full_name 欄位時視為「不修改」，而非清空——
    用 model_fields_set 區分「欄位不存在」與「明確傳 null」。"""
    if "full_name" in body.model_fields_set:
        current_user.full_name = (body.full_name or "").strip() or None
        log_action(db, current_user, "self_update_profile", "user", current_user.id, "full_name")
        db.commit()
        db.refresh(current_user)
    return _me_payload(current_user)


MIN_PASSWORD_LENGTH = 8


class ChangePasswordRequest(BaseModel):
    current_password: Optional[str] = None
    new_password: str
    keep_refresh_token: Optional[str] = None


@router.post("/me/password")
def change_my_password(body: ChangePasswordRequest, db: Session = Depends(get_db),
                       current_user: User = Depends(get_current_user)):
    """設定或變更自己的密碼。

    OAuth-only 帳號（hashed_password 為 None）免帶舊密碼——持有有效 access token
    即已完成身分驗證，要求一個不存在的舊密碼會讓這些帳號永遠設不了密碼。
    """
    if len(body.new_password or "") < MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"新密碼至少需要 {MIN_PASSWORD_LENGTH} 個字元")

    if current_user.hashed_password is not None:
        if not body.current_password or not verify_password(
                body.current_password, current_user.hashed_password):
            raise HTTPException(401, "目前密碼不正確")

    current_user.hashed_password = hash_password(body.new_password)

    # 密碼換了，其他裝置上的 session 一律作廢；呼叫端自己那一枚由 keep_refresh_token 指定保留
    q = db.query(RefreshToken).filter(RefreshToken.user_id == current_user.id,
                                      RefreshToken.revoked == False)
    if body.keep_refresh_token:
        q = q.filter(RefreshToken.token != body.keep_refresh_token)
    for token in q.all():
        token.revoked = True

    log_action(db, current_user, "self_change_password", "user", current_user.id, "hashed_password")
    db.commit()
    return {"message": "密碼已更新"}


@router.post("/me/logout-all")
def logout_all_devices(db: Session = Depends(get_db),
                       current_user: User = Depends(get_current_user)):
    """撤銷本帳號所有 refresh token（含呼叫端自己），前端隨後導回登入頁。"""
    count = 0
    for token in db.query(RefreshToken).filter(
            RefreshToken.user_id == current_user.id,
            RefreshToken.revoked == False).all():
        token.revoked = True
        count += 1
    log_action(db, current_user, "self_logout_all", "user", current_user.id,
               f"revoked={count}")
    db.commit()
    return {"message": "已登出所有裝置"}


@router.post("/me/unlink/{provider}")
def unlink_provider(provider: str, current_user: User = Depends(get_current_user)):
    """已停用：google_id/line_id 舊式綁定已無登入用途；LINE 逐筆解綁見
    `DELETE /auth/me/line/{id}`（Task 2）。"""
    raise HTTPException(410, "第三方登入已停用")


@router.delete("/me/line/{line_account_id}")
def unlink_line_account(line_account_id: int, db: Session = Depends(get_db),
                        current_user: User = Depends(get_current_user)):
    """解除單一 LINE 綁定（user_line_accounts 逐筆解綁，一帳號可綁多個 LINE）。"""
    row = db.query(UserLineAccount).filter(
        UserLineAccount.id == line_account_id,
        UserLineAccount.user_id == current_user.id,
    ).first()
    if not row:
        raise HTTPException(404, "找不到該 LINE 綁定")
    db.delete(row)
    log_action(db, current_user, "self_unlink_line", "user", current_user.id, "user_line_accounts")
    db.commit()
    db.refresh(current_user)
    return _me_payload(current_user)


BIND_CODE_TTL_MINUTES = 10

@router.post("/me/line/bind-code")
def create_line_bind_code(db: Session = Depends(get_db),
                          current_user: User = Depends(get_current_user)):
    """產生 LINE 官方帳號綁定碼：6 位數、10 分鐘效期、單次使用。
    產新碼即作廢本人舊碼；使用者加官方帳號好友後在聊天輸入此碼完成綁定（webhook 處理）。"""
    db.query(LineBindCode).filter(LineBindCode.user_id == current_user.id).delete()
    code = None
    for _ in range(20):  # 撞碼重試：同時有效碼約莫個位數，20 次必然足夠
        candidate = f"{secrets.randbelow(1_000_000):06d}"
        clash = db.query(LineBindCode).filter(
            LineBindCode.code == candidate,
            LineBindCode.used_at == None,
            LineBindCode.expires_at > datetime.utcnow()).first()
        if not clash:
            code = candidate
            break
    if code is None:
        raise HTTPException(500, "無法產生綁定碼，請稍後再試")
    row = LineBindCode(code=code, user_id=current_user.id,
                       expires_at=datetime.utcnow() + timedelta(minutes=BIND_CODE_TTL_MINUTES))
    db.add(row)
    log_action(db, current_user, "self_line_bind_code", "user", current_user.id, "line_bind_codes")
    db.commit()
    oa = settings.LINE_OA_BASIC_ID
    return {
        "code": code,
        "expires_at": row.expires_at.isoformat() + "Z",
        "oa_add_url": f"https://line.me/R/ti/p/{oa}" if oa else None,
    }


class ExchangeRequest(BaseModel):
    code: str

@router.post("/exchange", response_model=TokenResponse)
def exchange_login_code(body: ExchangeRequest, request: Request):
    """F-7：用一次性 code 換取登入 token（OAuth callback 不再把 token 放 URL）"""
    _rate_limit(request, "exchange", 30)
    entry = _login_handoff.pop(body.code, None)  # 一次性使用
    if not entry:
        raise HTTPException(400, "登入碼無效或已使用")
    bundle, exp = entry
    if exp < time.time():
        raise HTTPException(400, "登入碼已過期")
    return TokenResponse(**bundle)


@router.get("/google/url")
def google_url(invite_token: str = None):
    raise HTTPException(410, "第三方登入已停用")

@router.post("/google/token", response_model=TokenResponse)
def google_token(body: OAuthCallbackRequest, request: Request, db: Session = Depends(get_db)):
    raise HTTPException(410, "第三方登入已停用")


@router.get("/google/bind-url")
def google_bind_url(current_user: User = Depends(get_current_user)):
    """已停用：Google OAuth 僅保留 LINE 綁定用途，Google 綁定/登入一律關閉。"""
    raise HTTPException(410, "第三方登入已停用")


@router.post("/me/link/google")
def link_google(body: OAuthCallbackRequest, db: Session = Depends(get_db),
                      current_user: User = Depends(get_current_user)):
    raise HTTPException(410, "第三方登入已停用")


@router.get("/line/url")
def line_url(response: Response, invite_token: str = None):
    """已停用：LINE 登入關閉，綁定改走 /auth/line/bind-start 一鍵綁定流程。"""
    raise HTTPException(410, "第三方登入已停用")

@router.post("/line/token", response_model=TokenResponse)
def line_token(body: OAuthCallbackRequest, request: Request, db: Session = Depends(get_db)):
    """已停用：LINE 登入關閉，綁定改走 /auth/line/bind-start 一鍵綁定流程。"""
    raise HTTPException(410, "第三方登入已停用")


class UserCreateInternal(BaseModel):
    username: str
    email: str
    full_name: Optional[str] = None
    password: str
    role: str = "end_user"          # 預設最低權限；公開註冊一律強制 end_user
    invite_token: Optional[str] = None

@router.post("/register")
async def register(body: UserCreateInternal, request: Request, db: Session = Depends(get_db),
                   x_service_key: str = Header(None),
                   authorization: str = Header(None)):
    """建立帳號。
    F-1 修補：公開註冊一律需「有效邀請連結」，且角色強制 end_user（杜絕外部指定 role 提權）。
    內部建帳號（指定 role）需帶正確 x-service-key 或 symotus_admin JWT。
    Task 5：不論公開邀請或內部建帳，建出的帳號一律不綁 Camera Backend（camera_email 為 None）。
    """
    is_internal = bool(CAMERA_SERVICE_KEY) and x_service_key == CAMERA_SERVICE_KEY
    if not is_internal and authorization:
        try:
            token = authorization.replace("Bearer ", "")
            payload = decode_token(token)
            if payload.get("role") == "symotus_admin":
                is_internal = True
        except Exception:
            pass
    if not is_internal:
        _rate_limit(request, "register", 5)

    def create_account():
        invite = None
        if not is_internal:
            # 公開路徑：必須有有效邀請；角色固定 end_user
            if not body.invite_token:
                raise HTTPException(403, "需要有效的邀請連結才能註冊")
            invite = db.query(InviteToken).filter(
                InviteToken.token == body.invite_token,
                InviteToken.status == "pending",
                InviteToken.expires_at > datetime.utcnow(),
            ).first()
            if not invite:
                raise HTTPException(400, "邀請連結無效或已過期")
            if invite.email and invite.email.strip().casefold() != (body.email or "").strip().casefold():
                raise HTTPException(400, "此邀請連結限定特定 Email 使用")

        # 子專案 4A：組織邀請 → 註冊後直接成為該組織成員（先驗證，避免建了帳號才失敗）
        org_invite = None
        if invite and invite.org_id:
            from models import Organization, OrgJobRole
            inv_org = db.get(Organization, invite.org_id)
            inv_role = db.get(OrgJobRole, invite.job_role_id) if invite.job_role_id else None
            if inv_org is None or inv_org.status != "active" or inv_role is None or inv_role.org_id != inv_org.id:
                raise HTTPException(400, "邀請的組織或職務已不存在，請向邀請人索取新的連結")
            org_invite = (inv_org, inv_role)

        # 公開邀請路徑：角色依邀請指定（「reseller」需發邀請者為 platform admin）
        invite_role = "end_user"
        if invite and invite.intended_role == "reseller":
            inviter = db.query(User).filter(User.id == invite.reseller_id).first()
            if inviter and inviter.role == "symotus_admin":
                invite_role = "reseller"

        email = (body.email or "").strip().casefold()
        existing = db.query(User).filter(
            (User.username == body.username) | (func.lower(User.email) == email)
        ).first()
        if existing:
            raise HTTPException(400, "帳號或 Email 已存在")

        hashed = hash_password(body.password)  # 先算好（耗時），再進入寫入

        if invite:
            # 單次使用邀請：在建帳號的同一個交易裡先以條件式更新「搶下」邀請；
            # 併發時只有一個請求能把 pending 改成 accepted，其餘一律 400、不建帳號
            now = datetime.utcnow()
            claimed = db.query(InviteToken).filter(
                InviteToken.id == invite.id,
                InviteToken.status == "pending",
                InviteToken.expires_at > now,
            ).update({"status": "accepted", "accepted_at": now}, synchronize_session=False)
            if claimed != 1:
                db.rollback()
                raise HTTPException(400, "邀請連結已被使用或已過期")

        # email 統一存小寫，登入以大小寫不敏感比對
        user = User(
            username=body.username,
            email=email,
            full_name=body.full_name,
            hashed_password=hashed,
            role=body.role if is_internal else (TIER_LEGACY_ROLE[org_invite[0].tier] if org_invite else invite_role),
            is_active=True,
            reseller_id=None if org_invite else (invite.reseller_id if invite else None),
        )
        db.add(user)
        db.flush()
        if org_invite:
            from permissions.org_roles import assign_member, InvariantError as RoleInvariantError
            from routers.orgs import _sync_camera_binding
            try:
                assign_member(db, user, org_invite[0], org_invite[1])
            except RoleInvariantError as e:
                db.rollback()
                raise HTTPException(400, str(e))
            _sync_camera_binding(db, user, org_invite[0])

        # Task 5：register 不再繼承 invite.camera_email/camera_user_id——公開邀請/內部建帳路徑
        # 建出的帳號 camera_email 一律 None（非 admin 不再綁 Camera Backend）。
        ensure_org(db, user)
        if invite:
            inviter = db.query(User).filter(User.id == invite.reseller_id).first()
            for cam_id in invite.camera_ids or []:
                # 發邀請者可能在這段期間失去這台相機：略過那一台，不讓整個註冊失敗
                if inviter is None or shareable_level(db, inviter, cam_id) is None:
                    logger.warning("register: 邀請 %s 夾帶的相機 %s 已不能由發邀請者授權，略過", invite.id, cam_id)
                    continue
                try:
                    with db.begin_nested():
                        grant_to_user(db, cam_id, user, "photos_stream", by=inviter)
                except InvariantError as e:
                    logger.warning("register: 邀請 %s 夾帶的相機 %s 無法授權：%s", invite.id, cam_id, e)
            # status／accepted_at 已由上面的條件式更新寫入；這裡同步記憶體中的物件並補 accepted_by
            invite.status = "accepted"; invite.accepted_by = user.id
        db.commit()  # 帳號、成員資格、相機授權、邀請狀態一次 commit
        db.refresh(user)
        return user, (user.id, user.email, user.role, user.camera_email)

    user, who = await run_in_threadpool(create_account)

    camera_tokens = await get_camera_token(*who)

    def issue_tokens():
        access_token = create_access_token(user, db)
        refresh = create_refresh_token()
        db.add(RefreshToken(user_id=user.id, token=refresh,
            expires_at=datetime.utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)))
        db.commit()
        return access_token, refresh

    access_token, refresh = await run_in_threadpool(issue_tokens)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh,
        expires_in=settings.JWT_EXPIRE_MINUTES * 60,
        camera_access_token=camera_tokens.get("access_token"),
        camera_refresh_token=camera_tokens.get("refresh_token"),
    )

