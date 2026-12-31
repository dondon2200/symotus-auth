from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, Date, ForeignKey, ARRAY, UniqueConstraint, Float, Index, LargeBinary, text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship, backref, declarative_base
from datetime import datetime
import uuid

Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)
    full_name = Column(String, nullable=True)
    hashed_password = Column(String, nullable=True)  # nullable for OAuth-only users
    role = Column(String, nullable=False, default="end_user")  # symotus_admin | reseller | end_user
    is_active = Column(Boolean, default=True)
    # 工程模式：前端顯示工程測試用的隱藏設定（例：拍照星期 DAY0–DAY6、OSD 字幕）。
    # 只影響畫面；由 symotus_admin 在帳號管理切換，寫進 JWT 與 /auth/me。
    engineering_mode = Column(Boolean, nullable=False, default=False, server_default="false")
    # 可讀取全部縮時影片：任務頁看得到所有人的任務並可播放／下載／分享，但不能改、刪、
    # 續傳別人的任務（routers/jobs.py 的 _scope_for_read）。admin 在帳號管理切換，
    # 寫進 JWT 與 /auth/me。設計：symotus-frontend docs/superpowers/specs/2026-10-26-jobs-view-all-flag-design.md
    jobs_view_all = Column(Boolean, nullable=False, default=False, server_default="false")
    # 組織制權限（spec 2026-12-02-org-permission-model-design.md）：NULL = 訪客，不屬於任何組織
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=True, index=True)
    job_role = Column(String, nullable=True)  # 例 reseller.installer；org_id 為 NULL 時也必須是 NULL
    # 子專案 4A：帳號的職務（指向自己組織的 org_job_roles）。job_role 字串保留到清理階段，只存範本代號
    job_role_id = Column(Integer, ForeignKey("org_job_roles.id"), nullable=True, index=True)
    reseller_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # end_user -> reseller
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Camera Backend 帳號對應
    camera_email = Column(String, nullable=True)      # Camera Backend 對應帳號 email
    camera_user_id = Column(Integer, nullable=True)   # Camera Backend 的真實 user_id

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    camera_accesses = relationship("CameraAccess", foreign_keys="CameraAccess.user_id", back_populates="user")
    granted_accesses = relationship("CameraAccess", foreign_keys="CameraAccess.granted_by", back_populates="granter")
    sent_invites = relationship("InviteToken", foreign_keys="InviteToken.reseller_id", back_populates="reseller")


class UserLineAccount(Base):
    """Symotus 帳號 ↔ LINE 帳號多對多：一帳號可綁多個 LINE，一個 LINE 也可綁多個帳號。
    is_active：同一 line_user_id 的多列中最多一列 True（程式維護，非 DB 約束），
    代表 LINE AI 助理的「作用中」帳號；通知不看此欄位（推播給所有綁定帳號的聯集）。"""
    __tablename__ = "user_line_accounts"
    __table_args__ = (UniqueConstraint("user_id", "line_user_id",
                                       name="uq_user_line_accounts_user_line"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    line_user_id = Column(String, nullable=False, index=True)
    display_name = Column(String, nullable=True)
    picture_url = Column(String, nullable=True)
    is_active = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    # order_by：id 遞增，讓 User.line_accounts[0] 這類存取有穩定、可預期的順序
    # （原本是無序 backref，同一 line_user_id 底下哪列排第一是不確定的）。
    user = relationship("User", backref=backref("line_accounts", order_by="UserLineAccount.id"))


class LineBindCode(Base):
    """LINE 官方帳號綁定碼：網頁產生 6 位數字，使用者在官方帳號聊天輸入完成綁定。
    單次使用（used_at）、10 分鐘效期（expires_at）；產新碼時作廢同 user 舊碼。"""
    __tablename__ = "line_bind_codes"

    id = Column(Integer, primary_key=True)
    code = Column(String(6), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User")


class LineBindSession(Base):
    """LINE Login 一鍵綁定的一次性 session。

    身分留在後端：手機掃描桌機顯示的 QR 時，不需要在手機上重新登入平台。
    sid 等同憑證（持有者可把自己的 LINE 綁進該帳號），故 5 分鐘效期 + 單次使用。
    不用記憶體 dict：綁定跨裝置、跨數分鐘，auth 容器有 mem_limit 且部署會重建，
    state 一掉使用者就白掃一次 QR。"""
    __tablename__ = "line_bind_sessions"

    id = Column(Integer, primary_key=True)
    sid = Column(String, nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User")


class CameraAccess(Base):
    """已退場的舊授權表（子專案 5，2026-12-27）。

    權限只看 camera_ownership／camera_grants／guest_grants，開機通知看 camera_notify_prefs。
    這張表只在切換時由 permissions.retire 讀最後一次，之後不再讀寫；確認不需要退版後再用 migration 刪掉。"""
    __tablename__ = "camera_access"
    # 0-c：同一 (相機, 用戶) 只應有一列，杜絕重複列導致「取消一列另一列仍通知」。
    # 註：僅對新建立的資料表生效；既有正式庫的重複列由執行期 update-all 邏輯容錯處理。
    __table_args__ = (UniqueConstraint("camera_id", "user_id", name="uq_camera_access_camera_user"),)

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)  # 現有後端的 camera ID
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    granted_by = Column(Integer, ForeignKey("users.id"), nullable=False)
    permission_level = Column(String, default="photos_stream", nullable=False)  # full / photos_stream / stream_only
    notify_on_online = Column(Boolean, default=True, nullable=False, server_default="true")  # 開機 LINE 通知
    invitation_id = Column(Integer, nullable=True, index=True)  # 來源邀請（D2）；舊資料為 NULL，撤銷時 fallback 比對 granted_by+permission_level
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", foreign_keys=[user_id], back_populates="camera_accesses")
    granter = relationship("User", foreign_keys=[granted_by], back_populates="granted_accesses")


class CameraNotifyPref(Base):
    """開機 LINE 通知的個人開關。沒有列＝不收。

    只記「想不想收」，不是授權：實際推播前仍要通過 permissions.engine 的 view。"""
    __tablename__ = "camera_notify_prefs"
    __table_args__ = (UniqueConstraint("user_id", "camera_id", name="uq_camera_notify_pref"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    camera_id = Column(Integer, nullable=False, index=True)
    enabled = Column(Boolean, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class InviteToken(Base):
    """二房東發出的邀請連結"""
    __tablename__ = "invite_tokens"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String, unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    reseller_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    camera_ids = Column(ARRAY(Integer), nullable=True)  # 邀請時預先分配的相機，null = 不預分配
    email = Column(String, nullable=True)  # 限定 email，null = 任何人都可以用
    # 接受邀請後賦予的角色（預設 end_user；僅 symotus_admin 發的邀請可指定 reseller）
    intended_role = Column(String, nullable=False, default="end_user")
    # reseller 邀請時預綁定的 Camera Backend 帳號（讓接受者一登入就能取 camera token、管理相機）
    camera_email = Column(String, nullable=True)
    camera_user_id = Column(Integer, nullable=True)
    # 子專案 4A：組織邀請。有 org_id 時，註冊後直接成為該組織成員並套用 job_role_id（intended_role 不再使用）
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=True)
    job_role_id = Column(Integer, nullable=True)
    status = Column(String, nullable=False, default="pending")  # pending | accepted | expired | revoked
    expires_at = Column(DateTime, nullable=False)
    accepted_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    accepted_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    reseller = relationship("User", foreign_keys=[reseller_id], back_populates="sent_invites")


class TechSupportGrant(Base):
    """二房東授權 Symotus 技術支援（48小時）"""
    __tablename__ = "tech_support_grants"

    id = Column(Integer, primary_key=True, index=True)
    reseller_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    granted_by = Column(Integer, ForeignKey("users.id"), nullable=False)
    camera_ids = Column(ARRAY(Integer), nullable=True)  # null = 該 reseller 全部相機
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class RefreshToken(Base):
    """JWT refresh token 管理"""
    __tablename__ = "refresh_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    token = Column(String, unique=True, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    revoked = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class TimelapsJob(Base):
    """縮時影片任務記錄，跨裝置同步"""
    __tablename__ = "timelapse_jobs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    job_id = Column(String, nullable=False, unique=True)  # Spark 的 job_id
    camera_id = Column(Integer, nullable=True)
    camera_name = Column(String, nullable=True)
    serial_id = Column(String, nullable=True)
    status = Column(String, nullable=False, default="processing")  # processing | completed | failed
    percent_complete = Column(Integer, default=0)
    start_date = Column(String, nullable=True)
    end_date = Column(String, nullable=True)
    fps = Column(Integer, nullable=True)
    resolution = Column(String, nullable=True)
    video_url = Column(String, nullable=True)        # Spark 完成後的下載 URL
    error_message = Column(String, nullable=True)   # 失敗原因
    image_count = Column(Integer, nullable=True)
    processing_time_secs = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # 任務完成時間（naive UTC），取自 Spark 回報。舊資料為 NULL。
    # （2026-08-20 版計費曾以此歸屬用量；計費 v2 已不計量，欄位保留供任務頁顯示。）
    completed_at = Column(DateTime, nullable=True)
    # Spark 回報的產出影片實際長度（秒）。舊資料為 NULL。
    # 不可用 image_count/fps 推算——image_count 是「可用的來源照片張數」，
    # Spark 依 target_duration_secs 抽樣，實測兩者差 2～6 倍且倍率不固定。
    video_duration_secs = Column(Float, nullable=True)
    # 建立時送給相機端縮時端點的參數（JSON 字串），失敗後重試照原樣再送。舊資料為 NULL。
    params = Column(Text, nullable=True)

    # 切日條件 collect_timelapse_secs 用 COALESCE(completed_at, created_at) 過濾，
    # 普通單欄索引吃不到，要用函式（expression）索引。目前表只有 22 列，感覺不到
    # 差別；這裡是為相機/任務量成長預先準備，不是在解決現在的效能問題。
    # PostgreSQL 與 SQLite（3.9+）都支援 expression index，SQLAlchemy 對兩者都能
    # 產生對應的 CREATE INDEX（測過 sqlite 可以建，不像 BillingSubscription/
    # BillingInvoice 那兩個部分唯一索引需要 postgresql_where/sqlite_where 分開處理
    # ——那兩個是「帶 WHERE 條件」的索引，sqlite 的 WHERE 語法與 PG 需要分開給；
    # 這裡單純是 expression 本身，不帶 WHERE，兩種方言共用同一個宣告即可）。
    # 既有正式庫（表已存在）另外在 main.py 的啟動 migration 補一次
    # CREATE INDEX IF NOT EXISTS，create_all 不會替既有表補索引。
    __table_args__ = (
        Index(
            "ix_timelapse_jobs_effective_time",
            func.coalesce(completed_at, created_at),
        ),
    )
# 注意：下面的欄位需要 ALTER TABLE 或在新環境自動建立
# TimelapsJob 額外欄位（已在 class 定義，這裡補充說明）

class GDriveJob(Base):
    """Google Drive 縮時影片任務（Auth Service 自己管理下載進度）"""
    __tablename__ = "gdrive_jobs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    folder_url = Column(String, nullable=True)              # 舊流程：公開分享連結（新流程不再使用）
    folder_id = Column(String, nullable=True)               # 新流程：Picker 選到的資料夾 id
    folder_name = Column(String, nullable=True)             # 資料夾顯示名稱（Picker 回傳）
    google_refresh_token = Column(String, nullable=True)    # 消費者 Drive refresh token（長任務續期下載用）
    status = Column(String, nullable=False, default="pending")
    # pending → listing → downloading → submitted → processing → completed | failed
    # 另有 interrupted：服務重啟／部署導致下載中斷，NAS 上的檔案仍在，可續傳
    total_images = Column(Integer, default=0)       # Drive 資料夾內圖片總數
    downloaded_count = Column(Integer, default=0)   # 已下載張數
    # 續傳用：重建下載清單所需的原始參數（JSON），沒有它就無法在重啟後接續
    job_params = Column(Text, nullable=True)
    spark_job_id = Column(String, nullable=True)    # Spark 回傳的 job_id
    fps = Column(Integer, default=30)
    resolution = Column(String, nullable=True)
    video_url = Column(String, nullable=True)
    error_message = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # 處理歷程各階段的完成時間（naive UTC）。updated_at 任何寫入都會變，不能拿來當階段時間。
    downloaded_at = Column(DateTime, nullable=True)   # 照片下載完、送出 Spark 的時間
    completed_at = Column(DateTime, nullable=True)    # Spark 完成或失敗的時間


class GoogleDriveCredential(Base):
    """使用者長期綁定的 Google Drive 憑證（redirect flow 用）。

    一位使用者一組。refresh_token 讓後端能隨時換發 access token：
    給 Picker 用、也給下載 pipeline 用，因此前端不必再自己跑 OAuth 彈窗。
    """
    __tablename__ = "google_drive_credentials"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False, index=True)
    refresh_token = Column(String, nullable=False)
    google_email = Column(String, nullable=True)     # 顯示用：「已連接 xxx@gmail.com」
    scope = Column(String, nullable=True)            # 實際取得的 scope
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class FeaturePolicy(Base):
    """功能權限政策：被分享者（camera_access）依授權等級可用的功能。
    單一事實來源；種子預設 = 原硬編碼行為。admin 角色不受政策限制。"""
    __tablename__ = "feature_policies"

    id = Column(Integer, primary_key=True, index=True)
    feature_key = Column(String, unique=True, nullable=False, index=True)  # 例 camera.control
    # 最低需求等級：stream_only < photos_stream < full < owner_only（owner_only=被分享者一律不可）
    min_level = Column(String, nullable=False, default="full")
    enabled = Column(Boolean, nullable=False, default=True)  # false = 功能對被分享者全面停用
    description = Column(String, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, nullable=True)


class RolePolicy(Base):
    """角色權限政策：reseller／end_user 能不能做某個動作（目錄在 role_policies.py）。
    symotus_admin 不存列、程式一律放行。與 FeaturePolicy（被分享者依授權等級）是兩張表、兩種語意。
    設計：symotus-frontend docs/superpowers/specs/2026-11-04-role-policies-design.md"""
    __tablename__ = "role_policies"
    __table_args__ = (UniqueConstraint("feature_key", "role", name="uq_role_policies_key_role"),)

    id = Column(Integer, primary_key=True, index=True)
    feature_key = Column(String, nullable=False, index=True)  # 例 camera.create
    role = Column(String, nullable=False)                     # reseller | end_user
    allowed = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, nullable=True)


class AuditLog(Base):
    """帳號/授權管理操作稽核（誰、何時、對誰做了什麼）"""
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    actor_id = Column(Integer, nullable=True)          # 操作者 user id；service key 操作為 None
    actor_username = Column(String, nullable=True)     # 快照，避免帳號改名/刪除後無法追溯
    action = Column(String, nullable=False, index=True)  # e.g. update_user / grant_access / revoke_invitation
    target_type = Column(String, nullable=True)        # user / camera_access / invitation / invite_token / support_grant
    target_id = Column(Integer, nullable=True)
    detail = Column(String, nullable=True)             # 精簡描述（變更欄位、相機 id 等）
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class CameraInvitation(Base):
    """相機存取邀請（連結式，點連結接受）"""
    __tablename__ = "camera_invitations"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String, unique=True, nullable=False, index=True)        # 分享連結 token
    inviter_id = Column(Integer, ForeignKey("users.id"), nullable=False)   # 邀請者
    invitee_id = Column(Integer, ForeignKey("users.id"), nullable=True)    # 接受者（接受後填入）
    camera_id = Column(Integer, nullable=False)
    camera_name = Column(String, nullable=True)                            # 方便顯示
    status = Column(String, default="pending")                             # pending / accepted / declined
    note = Column(String, nullable=True)
    permission_level = Column(String, default="photos_stream", nullable=False)  # full / photos_stream / stream_only
    expires_at = Column(DateTime, nullable=True)                           # None = 不過期
    created_at = Column(DateTime, default=datetime.utcnow)
    responded_at = Column(DateTime, nullable=True)
    is_public = Column(Boolean, default=False, nullable=False, server_default="false")  # 公開連結，不需登入

    # 自助建帳（spec 2026-09-02）
    invitee_email = Column(String, nullable=True)                                   # 指定對象；有值則建帳與接受都須為此 email
    signup_limit = Column(Integer, nullable=True)                                   # 可自助建帳人數上限；NULL 視為 10
    signup_count = Column(Integer, default=0, nullable=False, server_default="0")   # 已自助建帳人數
    org_id = Column(Integer, nullable=True)  # 連結屬於哪個組織（組織制權限；發連結者離職連結不跟著消失）


class CameraAccessRequest(Base):
    """相機存取權限請求（2026-11-23）。

    新增相機時掃到「系統裡已經有、但自己沒權限」的相機，使用者送出一筆請求；
    該相機的全功能管理者（camera_access.permission_level=full）或 symotus_admin 核准時
    選定權限等級並建立 camera_access，拒絕則只改狀態。
    同一 (相機, 請求者) 同時只會有一筆 pending（程式層檢查，重複送出回傳既有那筆）。
    時間戳為 naive UTC。"""
    __tablename__ = "camera_access_requests"

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)             # Camera Backend 的 camera ID
    camera_name = Column(String, nullable=True)                          # 送出當下的相機名稱，方便顯示
    requester_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    note = Column(String, nullable=True)                                 # 請求者留言
    status = Column(String, default="pending", nullable=False, index=True)  # pending / approved / rejected
    permission_level = Column(String, nullable=True)                     # 核准時授予的等級
    decided_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    decided_at = Column(DateTime, nullable=True)


# ── Billing 計費模組 v2：按相機訂閱 ─────────────────────────────────
# 設計見 symotus-frontend/docs/superpowers/specs/2026-10-07-camera-subscription-billing-design.md
# 金額一律整數 TWD；日期（帳單日、截止日、付款日）一律存台北日期（Date），時間戳存 naive UTC。
# 2026-08-20 版的 billing_plans / billing_customers / billing_subscriptions / billing_invoices /
# billing_invoice_lines / billing_usage_daily 表仍留在正式庫、不再讀寫；確認 v2 穩定後另開工單 DROP。

class BillingPlanV2(Base):
    """方案 = 合約期 × 繳費週期 × 每期金額 的一種組合。月約年繳不允許（spec D2）。"""
    __tablename__ = "billing_plans_v2"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    term = Column(String, nullable=False)    # monthly | semiannual | annual
    cycle = Column(String, nullable=False)   # monthly | yearly
    price = Column(Integer, nullable=False)  # 每期金額 TWD，0 合法（免費）
    # 一次性費用（例：採購訂閱的相機採購款）：建立訂閱時另開一張帳單。NULL/0 = 沒有。
    one_time_fee = Column(Integer, nullable=True)
    one_time_label = Column(String(50), nullable=True)
    # 方案內容，一行一項；只給客戶看，不快照到訂閱（2026-11-16 官網方案 spec §5）
    features = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class BillingSubscriptionV2(Base):
    """一台相機一份訂閱。plan_name/term/cycle/price 建立時快照，方案改價不影響。

    同一台相機同時最多一份 scheduled/active/suspended：router 端先查再寫擋不住並發，
    部分唯一索引是最後防線。"""
    __tablename__ = "billing_subscriptions_v2"
    __table_args__ = (
        Index(
            "uq_billing_sub_v2_camera_open",
            "camera_id",
            unique=True,
            postgresql_where=text("status IN ('scheduled', 'active', 'suspended')"),
            sqlite_where=text("status IN ('scheduled', 'active', 'suspended')"),
        ),
        Index("ix_billing_sub_v2_camera_status", "camera_id", "status"),
    )

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    camera_name = Column(String, nullable=True)     # 建立時快照，帳單沿用
    camera_serial = Column(String, nullable=True)   # NAS 目錄名；鎖定時擋 /cameras/nas/image 用
    customer_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)  # 付款人（reseller）
    plan_id = Column(Integer, ForeignKey("billing_plans_v2.id"), nullable=False)
    plan_name = Column(String, nullable=False)
    term = Column(String, nullable=False)
    cycle = Column(String, nullable=False)
    price = Column(Integer, nullable=False)
    one_time_fee = Column(Integer, nullable=True)   # 建立時快照（可議價覆寫）；帳單在建立時開好
    one_time_label = Column(String(50), nullable=True)
    start_date = Column(Date, nullable=False)       # 第一期帳單日（台北）
    anchor_day = Column(Integer, nullable=False)    # = start_date.day，1–31
    term_start = Column(Date, nullable=False)       # 目前合約期起點；年約續約時往後推 12 個月；半年約期滿轉月約時 = 到期日
    auto_renew = Column(Boolean, nullable=False, default=True)
    cancel_at = Column(Date, nullable=True)         # 「到期不續約」的生效日（台北）；NULL = 未設
    status = Column(String, nullable=False, default="active")  # scheduled | active | suspended | ended
    suspended_at = Column(DateTime, nullable=True)
    ended_at = Column(DateTime, nullable=True)
    end_reason = Column(String, nullable=True)      # not_renewed | terminated | non_payment
    lock_released_at = Column(DateTime, nullable=True)
    note = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class CameraServiceHold(Base):
    """相機停拍、停上傳「想要的狀態」與有沒有送達 Camera Backend（services/service_hold.py）。

    一台相機一列，跟著相機而不是跟著訂閱：結束後另開新訂閱時，要能放開舊訂閱留下的停拍。"""
    __tablename__ = "camera_service_holds"

    camera_id = Column(Integer, primary_key=True, autoincrement=False)
    # 最後一次要求來自哪份訂閱，畫面依此決定顯示在哪一份上
    subscription_id = Column(Integer, ForeignKey("billing_subscriptions_v2.id"), nullable=False)
    hold = Column(Boolean, nullable=False)          # true＝停拍停上傳；false＝恢復
    version = Column(Integer, nullable=False, default=1)   # 每次改要求就 +1，避免把舊要求的結果記到新要求上
    requested_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    delivered_at = Column(DateTime, nullable=True)  # Camera Backend 收下的時間；NULL＝還沒送達
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=True)      # 下次補送時間；NULL＝不自動補送
    last_error = Column(String(40), nullable=True)  # 錯誤代碼（service_hold.ERR_*）


class BillingBill(Base):
    """一份訂閱的一期應繳款。

    UNIQUE(subscription_id, kind, period_start) 不排除作廢：帳單由排程自動補開，
    若作廢後可重開，排程隔天就會把它補回來（spec §6.4）。
    kind：period＝週期帳單（排程開）；one_time＝一次性費用（建立訂閱時開，排程不碰）。"""
    __tablename__ = "billing_bills"
    __table_args__ = (
        UniqueConstraint("subscription_id", "kind", "period_start", name="uq_billing_bill_sub_kind_period"),
        Index("ix_billing_bill_customer_status", "customer_id", "status"),
        Index("ix_billing_bill_status_due", "status", "due_date"),
    )

    id = Column(Integer, primary_key=True, index=True)
    subscription_id = Column(Integer, ForeignKey("billing_subscriptions_v2.id"), nullable=False, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    camera_name = Column(String, nullable=True)
    plan_name = Column(String, nullable=True)
    cycle = Column(String, nullable=False)
    kind = Column(String, nullable=False, default="period", server_default="period")  # period | one_time
    label = Column(String(50), nullable=True)       # one_time 的名稱（例「相機採購款」）
    period_start = Column(Date, nullable=False)     # = 帳單日
    period_end = Column(Date, nullable=False)       # 下一期帳單日（半開區間）
    due_date = Column(Date, nullable=False)
    amount = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="unpaid")  # unpaid | paid | void
    paid_on = Column(Date, nullable=True)           # 客戶實際付款日
    paid_at = Column(DateTime, nullable=True)       # admin 確認時間
    paid_note = Column(Text, nullable=True)
    paid_via_report_id = Column(Integer, nullable=True)
    pending_report_id = Column(Integer, nullable=True, index=True)  # 目前所在的 pending 回報
    voided_at = Column(DateTime, nullable=True)
    void_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class BillingPaymentReport(Base):
    """reseller 送出的「我已付款」。回報本身不改帳單狀態，admin 確認後才算已繳。"""
    __tablename__ = "billing_payment_reports"
    __table_args__ = (
        Index("ix_billing_report_status_created", "status", "created_at"),
        Index("ix_billing_report_customer_status", "customer_id", "status"),
    )

    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    paid_on = Column(Date, nullable=False)
    amount = Column(Integer, nullable=False)
    method = Column(String, nullable=False)          # transfer | cash | other
    account_last5 = Column(String(5), nullable=True)
    note = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="pending")  # pending | confirmed | rejected | withdrawn
    reviewed_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    review_note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class BillingPaymentReportBill(Base):
    """回報當下勾了哪些帳單（歷史，不刪）。confirmed 在審核時逐張寫入。"""
    __tablename__ = "billing_payment_report_bills"

    report_id = Column(Integer, ForeignKey("billing_payment_reports.id"), primary_key=True)
    bill_id = Column(Integer, ForeignKey("billing_bills.id"), primary_key=True)
    amount_snapshot = Column(Integer, nullable=False)
    confirmed = Column(Boolean, nullable=True)


class BillingPaymentReceipt(Base):
    """收據檔案。存 DB 而不是檔案系統：auth 容器沒有自己的持久化 volume，量也小（spec §11.1）。"""
    __tablename__ = "billing_payment_receipts"

    report_id = Column(Integer, ForeignKey("billing_payment_reports.id"), primary_key=True)
    content_type = Column(String, nullable=False)
    data = Column(LargeBinary, nullable=False)
    sha256 = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class BillingSetting(Base):
    """計費設定（key/value）。目前只有 payment_instructions。"""
    __tablename__ = "billing_settings"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ── 組織制權限（spec 2026-12-02-org-permission-model-design.md §3）──────────────
# 寫入一律走 permissions/writes.py，router 不直接寫這幾張表。

class Organization(Base):
    """組織：admin（Symotus 本身，只有一個）／reseller（代理商）／end_user（客戶公司）。"""
    __tablename__ = "organizations"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    tier = Column(String, nullable=False, index=True)           # admin | reseller | end_user
    status = Column(String, nullable=False, default="active")   # active | disabled
    merged_into_id = Column(Integer, ForeignKey("organizations.id"), nullable=True)  # 合併後指向存續組織
    created_at = Column(DateTime, default=datetime.utcnow)
    created_by = Column(Integer, nullable=True)

    # 資料庫層保證只有一個 admin 組織
    __table_args__ = (
        Index("uq_organizations_single_admin", "tier", unique=True,
              postgresql_where=text("tier = 'admin'"), sqlite_where=text("tier = 'admin'")),
    )


class JobRolePermission(Base):
    """職務 × 動作的勾選（目錄在 permissions/catalog.py；seed 只補缺列、不覆寫 admin 調整值）。"""
    __tablename__ = "job_role_permissions"
    __table_args__ = (UniqueConstraint("job_role", "action", name="uq_job_role_action"),)

    id = Column(Integer, primary_key=True, index=True)
    tier = Column(String, nullable=False)
    job_role = Column(String, nullable=False, index=True)
    action = Column(String, nullable=False)
    allowed = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, nullable=True)

class OrgJobRole(Base):
    """組織自己的職務（子專案 4A）。建組織時從 catalog.JOB_ROLES 範本複製；template_key 記錄來源範本。"""
    __tablename__ = "org_job_roles"
    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_org_job_role_name"),)

    id = Column(Integer, primary_key=True, index=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    template_key = Column(String, nullable=True)  # 例 admin.sysadmin；自訂職務為 NULL
    created_at = Column(DateTime, default=datetime.utcnow)
    created_by = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, nullable=True)


class OrgJobRoleAction(Base):
    """職務允許的動作：有列＝允許。寫入一律走 permissions/org_roles.py。"""
    __tablename__ = "org_job_role_actions"
    __table_args__ = (UniqueConstraint("role_id", "action", name="uq_org_job_role_action"),)

    id = Column(Integer, primary_key=True, index=True)
    role_id = Column(Integer, ForeignKey("org_job_roles.id", ondelete="CASCADE"), nullable=False, index=True)
    action = Column(String, nullable=False)


class CameraOwnership(Base):
    """相機的負責代理商（一台一列）。reseller_org_id 為 NULL = admin 直營。"""
    __tablename__ = "camera_ownership"

    camera_id = Column(Integer, primary_key=True)
    reseller_org_id = Column(Integer, ForeignKey("organizations.id"), nullable=True, index=True)
    source = Column(String, nullable=False, default="sync")  # sync | manual（manual 不被自動同步覆寫）
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, nullable=True)


class CameraGrant(Base):
    """跨組織授權：負責代理商或 admin → end_user 組織，level 是上限。"""
    __tablename__ = "camera_grants"
    __table_args__ = (
        Index("uq_camera_grants_active", "camera_id", "org_id", unique=True,
              postgresql_where=text("revoked_at IS NULL"),
              sqlite_where=text("revoked_at IS NULL")),
    )

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    granted_by_org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    level = Column(String, nullable=False)  # stream_only | photos_stream | full
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    revoked_at = Column(DateTime, nullable=True)
    revoke_reason = Column(String, nullable=True)
    # sync＝由舊表 camera_access 同步產生；manual＝透過組織授權 API 寫入（同步不再碰同一組相機與組織）
    source = Column(String, nullable=False, default="sync", server_default="sync")


class GuestGrant(Base):
    """訪客授權（透過分享連結）：綁個人帳號，最高 photos_stream，實際只給 view／stream／download。"""
    __tablename__ = "guest_grants"
    __table_args__ = (
        Index("uq_guest_grants_active", "camera_id", "user_id", unique=True,
              postgresql_where=text("revoked_at IS NULL"),
              sqlite_where=text("revoked_at IS NULL")),
    )

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    invitation_id = Column(Integer, nullable=True)
    level = Column(String, nullable=False)  # stream_only | photos_stream
    created_at = Column(DateTime, default=datetime.utcnow)
    revoked_at = Column(DateTime, nullable=True)
    revoke_reason = Column(String, nullable=True)


class ResellerCustomer(Base):
    """代理商可以看見、可以授權的客戶組織（D11：代理商之間看不到彼此的客戶）。"""
    __tablename__ = "reseller_customers"
    __table_args__ = (UniqueConstraint("reseller_org_id", "end_user_org_id", name="uq_reseller_customer"),)

    id = Column(Integer, primary_key=True, index=True)
    reseller_org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    end_user_org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class PermissionDiff(Base):
    """已停用（子專案 5）：影子比對期間留下的新舊規則差異紀錄，不再寫入。camera_id=0 代表組織層級動作。hits 是下限（節流期間的次數可能漏記）。"""
    __tablename__ = "permission_diffs"
    __table_args__ = (UniqueConstraint("user_id", "camera_id", "action", "legacy_result", "new_result",
                                       name="uq_permission_diff_key"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    camera_id = Column(Integer, nullable=False, default=0)
    action = Column(String, nullable=False)
    path = Column(String, nullable=True)
    legacy_result = Column(String, nullable=False)  # allow | deny
    new_result = Column(String, nullable=False)     # allow | deny | error
    reason = Column(Text, nullable=True)
    first_seen_at = Column(DateTime, default=datetime.utcnow)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    hits = Column(Integer, nullable=False, default=1)


class PermissionSetting(Base):
    """組織制權限的設定（key/value）：engine_mode（舊開關，只在切換檢查時讀）與 legacy_access_retired_at。"""
    __tablename__ = "permission_settings"

    key = Column(String, primary_key=True)
    value = Column(String, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = Column(Integer, nullable=True)
