from pydantic_settings import BaseSettings
from typing import Optional

class Settings(BaseSettings):
    DATABASE_URL: str
    JWT_SECRET: str
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 60   # 1hr
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # CI build 蓋上的版本碼（YYYYMMDDHHMM）；未設時為 "dev"。供 /version 回傳給前端比對是否更新
    BUILD_VERSION: str = "dev"
    PERMISSION_ENGINE: str = "legacy"  # 只供舊授權退場時判斷（permissions/retire.py）；現在只有組織制規則，沒有模式可切

    CAMERA_BACKEND_URL: str = "https://user.symotus.com/api"

    # Spark Timelapse Pipeline Service（縮時影片處理）
    SPARK_API_URL: str = "https://user.symotus.com/spark"
    SPARK_API_KEY: str = "5c036bfc702e1a7998a488e1cbed2f606d67b570586e3def24dba9bbf6a18016"
    # 本服務對外網址（給 Spark 完成後 server-to-server callback 用）。
    # 走正式對外網域 user.symotus.com 的 /auth-api 反代路徑（deploy-nginx-1 path 分流）。
    PUBLIC_BASE_URL: str = "https://user.symotus.com/auth-api"

    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None
    GOOGLE_REDIRECT_URI: Optional[str] = None
    # Drive 整頁 redirect 授權的 callback（須在 Google Console 註冊）
    GDRIVE_REDIRECT_URI: str = "https://user.symotus.com/auth-api/jobs/gdrive/oauth/callback"

    # LINE OAuth - 讀取 LINE_CHANNEL_ID / LINE_CHANNEL_SECRET
    LINE_CHANNEL_ID: Optional[str] = None
    LINE_CHANNEL_SECRET: Optional[str] = None
    LINE_LOGIN_CHANNEL_SECRET: Optional[str] = None  # LINE Login channel（OAuth 換 token 用）
    LINE_REDIRECT_URI: str = "https://user.symotus.com/auth-api/auth/line/callback"
    # LINE 官方帳號 basic ID（含 @，例如 "@123abcd"）——綁定碼流程的加好友連結用
    LINE_OA_BASIC_ID: Optional[str] = None

    # alias 讓舊程式碼也能用 LINE_CLIENT_ID
    @property
    def LINE_CLIENT_ID(self) -> Optional[str]:
        return self.LINE_CHANNEL_ID

    @property
    def LINE_CLIENT_SECRET(self) -> Optional[str]:
        # 優先用 LINE Login 專用 secret，沒設才 fallback 舊 channel secret
        return self.LINE_LOGIN_CHANNEL_SECRET or self.LINE_CHANNEL_SECRET

    FRONTEND_URL: str = "https://user.symotus.com"
    # 縮時影片公開分享連結的預設／最長有效天數
    VIDEO_SHARE_DEFAULT_DAYS: int = 7
    VIDEO_SHARE_MAX_DAYS: int = 30
    INVITE_EXPIRE_HOURS: int = 168

    class Config:
        env_file = ".env"

settings = Settings()
