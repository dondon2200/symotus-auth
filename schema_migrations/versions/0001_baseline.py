"""baseline：2026-12-27 的完整 schema

這一版要同時處理兩種資料庫：
1. 全新的庫：建出全部的表與索引。
2. 既有的庫（舊版 main.py startup 用 create_all＋ALTER 維護，沒有 alembic_version）：
   每一句都可重跑，已經有的就略過；缺的補上。所以不需要人工 `alembic stamp`。

DDL 是當時 models.py 的凍結副本，之後改 models 不要回頭改這個檔，另開新的 revision。

Revision ID: 0001
Revises:
"""
from alembic import op
from sqlalchemy import text

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TABLES = [
    """
    CREATE TABLE IF NOT EXISTS audit_logs (
        id SERIAL NOT NULL,
        actor_id INTEGER,
        actor_username VARCHAR,
        action VARCHAR NOT NULL,
        target_type VARCHAR,
        target_id INTEGER,
        detail VARCHAR,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS billing_plans_v2 (
        id SERIAL NOT NULL,
        name VARCHAR NOT NULL,
        description TEXT,
        term VARCHAR NOT NULL,
        cycle VARCHAR NOT NULL,
        price INTEGER NOT NULL,
        one_time_fee INTEGER,
        one_time_label VARCHAR(50),
        features TEXT,
        is_active BOOLEAN NOT NULL,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS billing_settings (
        key VARCHAR NOT NULL,
        value TEXT,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feature_policies (
        id SERIAL NOT NULL,
        feature_key VARCHAR NOT NULL,
        min_level VARCHAR NOT NULL,
        enabled BOOLEAN NOT NULL,
        description VARCHAR,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        updated_by INTEGER,
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS job_role_permissions (
        id SERIAL NOT NULL,
        tier VARCHAR NOT NULL,
        job_role VARCHAR NOT NULL,
        action VARCHAR NOT NULL,
        allowed BOOLEAN NOT NULL,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        updated_by INTEGER,
        PRIMARY KEY (id),
        CONSTRAINT uq_job_role_action UNIQUE (job_role, action)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS organizations (
        id SERIAL NOT NULL,
        name VARCHAR NOT NULL,
        tier VARCHAR NOT NULL,
        status VARCHAR NOT NULL,
        merged_into_id INTEGER,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        created_by INTEGER,
        PRIMARY KEY (id),
        FOREIGN KEY(merged_into_id) REFERENCES organizations (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS permission_diffs (
        id SERIAL NOT NULL,
        user_id INTEGER NOT NULL,
        camera_id INTEGER NOT NULL,
        action VARCHAR NOT NULL,
        path VARCHAR,
        legacy_result VARCHAR NOT NULL,
        new_result VARCHAR NOT NULL,
        reason TEXT,
        first_seen_at TIMESTAMP WITHOUT TIME ZONE,
        last_seen_at TIMESTAMP WITHOUT TIME ZONE,
        hits INTEGER NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_permission_diff_key UNIQUE (user_id, camera_id, action, legacy_result, new_result)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS permission_settings (
        key VARCHAR NOT NULL,
        value VARCHAR,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        updated_by INTEGER,
        PRIMARY KEY (key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS role_policies (
        id SERIAL NOT NULL,
        feature_key VARCHAR NOT NULL,
        role VARCHAR NOT NULL,
        allowed BOOLEAN NOT NULL,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        updated_by INTEGER,
        PRIMARY KEY (id),
        CONSTRAINT uq_role_policies_key_role UNIQUE (feature_key, role)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS camera_grants (
        id SERIAL NOT NULL,
        camera_id INTEGER NOT NULL,
        org_id INTEGER NOT NULL,
        granted_by_org_id INTEGER NOT NULL,
        level VARCHAR NOT NULL,
        created_by INTEGER,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        revoked_at TIMESTAMP WITHOUT TIME ZONE,
        revoke_reason VARCHAR,
        source VARCHAR DEFAULT 'sync' NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(org_id) REFERENCES organizations (id),
        FOREIGN KEY(granted_by_org_id) REFERENCES organizations (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS camera_ownership (
        camera_id SERIAL NOT NULL,
        reseller_org_id INTEGER,
        source VARCHAR NOT NULL,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        updated_by INTEGER,
        PRIMARY KEY (camera_id),
        FOREIGN KEY(reseller_org_id) REFERENCES organizations (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS org_job_roles (
        id SERIAL NOT NULL,
        org_id INTEGER NOT NULL,
        name VARCHAR NOT NULL,
        description VARCHAR,
        template_key VARCHAR,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        created_by INTEGER,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        updated_by INTEGER,
        PRIMARY KEY (id),
        CONSTRAINT uq_org_job_role_name UNIQUE (org_id, name),
        FOREIGN KEY(org_id) REFERENCES organizations (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reseller_customers (
        id SERIAL NOT NULL,
        reseller_org_id INTEGER NOT NULL,
        end_user_org_id INTEGER NOT NULL,
        created_by INTEGER,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        CONSTRAINT uq_reseller_customer UNIQUE (reseller_org_id, end_user_org_id),
        FOREIGN KEY(reseller_org_id) REFERENCES organizations (id),
        FOREIGN KEY(end_user_org_id) REFERENCES organizations (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS org_job_role_actions (
        id SERIAL NOT NULL,
        role_id INTEGER NOT NULL,
        action VARCHAR NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_org_job_role_action UNIQUE (role_id, action),
        FOREIGN KEY(role_id) REFERENCES org_job_roles (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL NOT NULL,
        username VARCHAR NOT NULL,
        email VARCHAR NOT NULL,
        full_name VARCHAR,
        hashed_password VARCHAR,
        role VARCHAR NOT NULL,
        is_active BOOLEAN,
        engineering_mode BOOLEAN DEFAULT 'false' NOT NULL,
        jobs_view_all BOOLEAN DEFAULT 'false' NOT NULL,
        org_id INTEGER,
        job_role VARCHAR,
        job_role_id INTEGER,
        reseller_id INTEGER,
        created_by INTEGER,
        camera_email VARCHAR,
        camera_user_id INTEGER,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(org_id) REFERENCES organizations (id),
        FOREIGN KEY(job_role_id) REFERENCES org_job_roles (id),
        FOREIGN KEY(reseller_id) REFERENCES users (id),
        FOREIGN KEY(created_by) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS billing_payment_reports (
        id SERIAL NOT NULL,
        customer_id INTEGER NOT NULL,
        paid_on DATE NOT NULL,
        amount INTEGER NOT NULL,
        method VARCHAR NOT NULL,
        account_last5 VARCHAR(5),
        note TEXT,
        status VARCHAR NOT NULL,
        reviewed_by INTEGER,
        reviewed_at TIMESTAMP WITHOUT TIME ZONE,
        review_note TEXT,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(customer_id) REFERENCES users (id),
        FOREIGN KEY(reviewed_by) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS billing_subscriptions_v2 (
        id SERIAL NOT NULL,
        camera_id INTEGER NOT NULL,
        camera_name VARCHAR,
        camera_serial VARCHAR,
        customer_id INTEGER NOT NULL,
        plan_id INTEGER NOT NULL,
        plan_name VARCHAR NOT NULL,
        term VARCHAR NOT NULL,
        cycle VARCHAR NOT NULL,
        price INTEGER NOT NULL,
        one_time_fee INTEGER,
        one_time_label VARCHAR(50),
        start_date DATE NOT NULL,
        anchor_day INTEGER NOT NULL,
        term_start DATE NOT NULL,
        auto_renew BOOLEAN NOT NULL,
        cancel_at DATE,
        status VARCHAR NOT NULL,
        suspended_at TIMESTAMP WITHOUT TIME ZONE,
        ended_at TIMESTAMP WITHOUT TIME ZONE,
        end_reason VARCHAR,
        lock_released_at TIMESTAMP WITHOUT TIME ZONE,
        note TEXT,
        created_by INTEGER,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(customer_id) REFERENCES users (id),
        FOREIGN KEY(plan_id) REFERENCES billing_plans_v2 (id),
        FOREIGN KEY(created_by) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS camera_access (
        id SERIAL NOT NULL,
        camera_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        granted_by INTEGER NOT NULL,
        permission_level VARCHAR NOT NULL,
        notify_on_online BOOLEAN DEFAULT 'true' NOT NULL,
        invitation_id INTEGER,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        CONSTRAINT uq_camera_access_camera_user UNIQUE (camera_id, user_id),
        FOREIGN KEY(user_id) REFERENCES users (id),
        FOREIGN KEY(granted_by) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS camera_access_requests (
        id SERIAL NOT NULL,
        camera_id INTEGER NOT NULL,
        camera_name VARCHAR,
        requester_id INTEGER NOT NULL,
        note VARCHAR,
        status VARCHAR NOT NULL,
        permission_level VARCHAR,
        decided_by INTEGER,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        decided_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(requester_id) REFERENCES users (id),
        FOREIGN KEY(decided_by) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS camera_invitations (
        id SERIAL NOT NULL,
        token VARCHAR NOT NULL,
        inviter_id INTEGER NOT NULL,
        invitee_id INTEGER,
        camera_id INTEGER NOT NULL,
        camera_name VARCHAR,
        status VARCHAR,
        note VARCHAR,
        permission_level VARCHAR NOT NULL,
        expires_at TIMESTAMP WITHOUT TIME ZONE,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        responded_at TIMESTAMP WITHOUT TIME ZONE,
        is_public BOOLEAN DEFAULT 'false' NOT NULL,
        invitee_email VARCHAR,
        signup_limit INTEGER,
        signup_count INTEGER DEFAULT '0' NOT NULL,
        org_id INTEGER,
        PRIMARY KEY (id),
        FOREIGN KEY(inviter_id) REFERENCES users (id),
        FOREIGN KEY(invitee_id) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS gdrive_jobs (
        id SERIAL NOT NULL,
        user_id INTEGER NOT NULL,
        folder_url VARCHAR,
        folder_id VARCHAR,
        folder_name VARCHAR,
        google_refresh_token VARCHAR,
        status VARCHAR NOT NULL,
        total_images INTEGER,
        downloaded_count INTEGER,
        job_params TEXT,
        spark_job_id VARCHAR,
        fps INTEGER,
        resolution VARCHAR,
        video_url VARCHAR,
        error_message VARCHAR,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        downloaded_at TIMESTAMP WITHOUT TIME ZONE,
        completed_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS google_drive_credentials (
        id SERIAL NOT NULL,
        user_id INTEGER NOT NULL,
        refresh_token VARCHAR NOT NULL,
        google_email VARCHAR,
        scope VARCHAR,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS guest_grants (
        id SERIAL NOT NULL,
        camera_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        invitation_id INTEGER,
        level VARCHAR NOT NULL,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        revoked_at TIMESTAMP WITHOUT TIME ZONE,
        revoke_reason VARCHAR,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS invite_tokens (
        id SERIAL NOT NULL,
        token VARCHAR NOT NULL,
        reseller_id INTEGER NOT NULL,
        camera_ids INTEGER[],
        email VARCHAR,
        intended_role VARCHAR NOT NULL,
        camera_email VARCHAR,
        camera_user_id INTEGER,
        org_id INTEGER,
        job_role_id INTEGER,
        status VARCHAR NOT NULL,
        expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        accepted_by INTEGER,
        accepted_at TIMESTAMP WITHOUT TIME ZONE,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        UNIQUE (token),
        FOREIGN KEY(reseller_id) REFERENCES users (id),
        FOREIGN KEY(org_id) REFERENCES organizations (id),
        FOREIGN KEY(accepted_by) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS line_bind_codes (
        id SERIAL NOT NULL,
        code VARCHAR(6) NOT NULL,
        user_id INTEGER NOT NULL,
        expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        used_at TIMESTAMP WITHOUT TIME ZONE,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS line_bind_sessions (
        id SERIAL NOT NULL,
        sid VARCHAR NOT NULL,
        user_id INTEGER NOT NULL,
        expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        used_at TIMESTAMP WITHOUT TIME ZONE,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS refresh_tokens (
        id SERIAL NOT NULL,
        user_id INTEGER NOT NULL,
        token VARCHAR NOT NULL,
        expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        revoked BOOLEAN,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id),
        UNIQUE (token)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tech_support_grants (
        id SERIAL NOT NULL,
        reseller_id INTEGER NOT NULL,
        granted_by INTEGER NOT NULL,
        camera_ids INTEGER[],
        expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        revoked_at TIMESTAMP WITHOUT TIME ZONE,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(reseller_id) REFERENCES users (id),
        FOREIGN KEY(granted_by) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS timelapse_jobs (
        id SERIAL NOT NULL,
        user_id INTEGER NOT NULL,
        job_id VARCHAR NOT NULL,
        camera_id INTEGER,
        camera_name VARCHAR,
        serial_id VARCHAR,
        status VARCHAR NOT NULL,
        percent_complete INTEGER,
        start_date VARCHAR,
        end_date VARCHAR,
        fps INTEGER,
        resolution VARCHAR,
        video_url VARCHAR,
        error_message VARCHAR,
        image_count INTEGER,
        processing_time_secs VARCHAR,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        updated_at TIMESTAMP WITHOUT TIME ZONE,
        completed_at TIMESTAMP WITHOUT TIME ZONE,
        video_duration_secs FLOAT,
        params TEXT,
        PRIMARY KEY (id),
        FOREIGN KEY(user_id) REFERENCES users (id),
        UNIQUE (job_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_line_accounts (
        id SERIAL NOT NULL,
        user_id INTEGER NOT NULL,
        line_user_id VARCHAR NOT NULL,
        display_name VARCHAR,
        picture_url VARCHAR,
        is_active BOOLEAN NOT NULL,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        CONSTRAINT uq_user_line_accounts_user_line UNIQUE (user_id, line_user_id),
        FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS billing_bills (
        id SERIAL NOT NULL,
        subscription_id INTEGER NOT NULL,
        camera_id INTEGER NOT NULL,
        customer_id INTEGER NOT NULL,
        camera_name VARCHAR,
        plan_name VARCHAR,
        cycle VARCHAR NOT NULL,
        kind VARCHAR DEFAULT 'period' NOT NULL,
        label VARCHAR(50),
        period_start DATE NOT NULL,
        period_end DATE NOT NULL,
        due_date DATE NOT NULL,
        amount INTEGER NOT NULL,
        status VARCHAR NOT NULL,
        paid_on DATE,
        paid_at TIMESTAMP WITHOUT TIME ZONE,
        paid_note TEXT,
        paid_via_report_id INTEGER,
        pending_report_id INTEGER,
        voided_at TIMESTAMP WITHOUT TIME ZONE,
        void_reason TEXT,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (id),
        CONSTRAINT uq_billing_bill_sub_kind_period UNIQUE (subscription_id, kind, period_start),
        FOREIGN KEY(subscription_id) REFERENCES billing_subscriptions_v2 (id),
        FOREIGN KEY(customer_id) REFERENCES users (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS billing_payment_receipts (
        report_id INTEGER NOT NULL,
        content_type VARCHAR NOT NULL,
        data BYTEA NOT NULL,
        sha256 VARCHAR(64) NOT NULL,
        created_at TIMESTAMP WITHOUT TIME ZONE,
        PRIMARY KEY (report_id),
        FOREIGN KEY(report_id) REFERENCES billing_payment_reports (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS billing_payment_report_bills (
        report_id INTEGER NOT NULL,
        bill_id INTEGER NOT NULL,
        amount_snapshot INTEGER NOT NULL,
        confirmed BOOLEAN,
        PRIMARY KEY (report_id, bill_id),
        FOREIGN KEY(report_id) REFERENCES billing_payment_reports (id),
        FOREIGN KEY(bill_id) REFERENCES billing_bills (id)
    )
    """,
]

# 既有的表後來才加的欄位與約束（原本在 main.py startup；順序保留）
LEGACY_ALTERS = [
    "ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS video_url TEXT",
    "ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS error_message TEXT",
    "ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS image_count INTEGER",
    "ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS processing_time_secs TEXT",
    "ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP",
    "ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS video_duration_secs DOUBLE PRECISION",
    "ALTER TABLE timelapse_jobs ADD COLUMN IF NOT EXISTS params TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS camera_email TEXT",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS token VARCHAR",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS permission_level VARCHAR DEFAULT 'photos_stream'",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS invitee_id INTEGER",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS responded_at TIMESTAMP",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS is_public BOOLEAN DEFAULT FALSE",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS invitee_email VARCHAR",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS signup_count INTEGER DEFAULT 0 NOT NULL",
    "ALTER TABLE camera_access ADD COLUMN IF NOT EXISTS permission_level VARCHAR DEFAULT 'photos_stream' NOT NULL",
    "ALTER TABLE camera_access ADD COLUMN IF NOT EXISTS notify_on_online BOOLEAN DEFAULT TRUE NOT NULL",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS engineering_mode BOOLEAN DEFAULT FALSE NOT NULL",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS jobs_view_all BOOLEAN DEFAULT FALSE NOT NULL",
    "ALTER TABLE camera_access ADD COLUMN IF NOT EXISTS invitation_id INTEGER",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS org_id INTEGER",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS job_role VARCHAR",
    "ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS org_id INTEGER",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS job_role_id INTEGER",
    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS org_id INTEGER",
    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS job_role_id INTEGER",
    "ALTER TABLE camera_grants ADD COLUMN IF NOT EXISTS source VARCHAR NOT NULL DEFAULT 'sync'",
    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS folder_id VARCHAR",
    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS folder_name VARCHAR",
    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS google_refresh_token VARCHAR",
    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS job_params TEXT",
    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS downloaded_at TIMESTAMP",
    "ALTER TABLE gdrive_jobs ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP",
    "UPDATE gdrive_jobs SET completed_at = updated_at WHERE completed_at IS NULL AND status IN ('completed', 'failed')",
    "ALTER TABLE gdrive_jobs ALTER COLUMN folder_url DROP NOT NULL",
    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS intended_role VARCHAR NOT NULL DEFAULT 'end_user'",
    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS camera_email VARCHAR",
    "ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS camera_user_id INTEGER",
    "ALTER TABLE user_line_accounts DROP CONSTRAINT IF EXISTS user_line_accounts_line_user_id_key",
    "ALTER TABLE user_line_accounts ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE billing_plans_v2 ADD COLUMN IF NOT EXISTS one_time_fee INTEGER",
    "ALTER TABLE billing_plans_v2 ADD COLUMN IF NOT EXISTS one_time_label VARCHAR(50)",
    "ALTER TABLE billing_plans_v2 ADD COLUMN IF NOT EXISTS features TEXT",
    "ALTER TABLE billing_subscriptions_v2 ADD COLUMN IF NOT EXISTS one_time_fee INTEGER",
    "ALTER TABLE billing_subscriptions_v2 ADD COLUMN IF NOT EXISTS one_time_label VARCHAR(50)",
    "ALTER TABLE billing_bills ADD COLUMN IF NOT EXISTS kind VARCHAR NOT NULL DEFAULT 'period'",
    "ALTER TABLE billing_bills ADD COLUMN IF NOT EXISTS label VARCHAR(50)",
    "ALTER TABLE billing_bills DROP CONSTRAINT IF EXISTS uq_billing_bill_sub_period",
    # ADD CONSTRAINT 沒有 IF NOT EXISTS
    """DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_billing_bill_sub_kind_period') THEN
            ALTER TABLE billing_bills ADD CONSTRAINT uq_billing_bill_sub_kind_period
                UNIQUE (subscription_id, kind, period_start);
        END IF;
    END $$""",
]

# 放在補欄位之後：索引可能建在後來才加的欄位上
INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_audit_logs_action ON audit_logs (action)",
    "CREATE INDEX IF NOT EXISTS ix_audit_logs_created_at ON audit_logs (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_audit_logs_id ON audit_logs (id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_plans_v2_id ON billing_plans_v2 (id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_feature_policies_feature_key ON feature_policies (feature_key)",
    "CREATE INDEX IF NOT EXISTS ix_feature_policies_id ON feature_policies (id)",
    "CREATE INDEX IF NOT EXISTS ix_job_role_permissions_id ON job_role_permissions (id)",
    "CREATE INDEX IF NOT EXISTS ix_job_role_permissions_job_role ON job_role_permissions (job_role)",
    "CREATE INDEX IF NOT EXISTS ix_organizations_id ON organizations (id)",
    "CREATE INDEX IF NOT EXISTS ix_organizations_tier ON organizations (tier)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_single_admin ON organizations (tier) WHERE tier = 'admin'",
    "CREATE INDEX IF NOT EXISTS ix_permission_diffs_id ON permission_diffs (id)",
    "CREATE INDEX IF NOT EXISTS ix_permission_diffs_user_id ON permission_diffs (user_id)",
    "CREATE INDEX IF NOT EXISTS ix_role_policies_feature_key ON role_policies (feature_key)",
    "CREATE INDEX IF NOT EXISTS ix_role_policies_id ON role_policies (id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_grants_camera_id ON camera_grants (camera_id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_grants_id ON camera_grants (id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_grants_org_id ON camera_grants (org_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_camera_grants_active ON camera_grants (camera_id, org_id) WHERE revoked_at IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_camera_ownership_reseller_org_id ON camera_ownership (reseller_org_id)",
    "CREATE INDEX IF NOT EXISTS ix_org_job_roles_id ON org_job_roles (id)",
    "CREATE INDEX IF NOT EXISTS ix_org_job_roles_org_id ON org_job_roles (org_id)",
    "CREATE INDEX IF NOT EXISTS ix_reseller_customers_end_user_org_id ON reseller_customers (end_user_org_id)",
    "CREATE INDEX IF NOT EXISTS ix_reseller_customers_id ON reseller_customers (id)",
    "CREATE INDEX IF NOT EXISTS ix_reseller_customers_reseller_org_id ON reseller_customers (reseller_org_id)",
    "CREATE INDEX IF NOT EXISTS ix_org_job_role_actions_id ON org_job_role_actions (id)",
    "CREATE INDEX IF NOT EXISTS ix_org_job_role_actions_role_id ON org_job_role_actions (role_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email ON users (email)",
    "CREATE INDEX IF NOT EXISTS ix_users_id ON users (id)",
    "CREATE INDEX IF NOT EXISTS ix_users_job_role_id ON users (job_role_id)",
    "CREATE INDEX IF NOT EXISTS ix_users_org_id ON users (org_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username ON users (username)",
    "CREATE INDEX IF NOT EXISTS ix_billing_payment_reports_id ON billing_payment_reports (id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_report_customer_status ON billing_payment_reports (customer_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_billing_report_status_created ON billing_payment_reports (status, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_billing_sub_v2_camera_status ON billing_subscriptions_v2 (camera_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_billing_subscriptions_v2_camera_id ON billing_subscriptions_v2 (camera_id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_subscriptions_v2_customer_id ON billing_subscriptions_v2 (customer_id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_subscriptions_v2_id ON billing_subscriptions_v2 (id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_billing_sub_v2_camera_open ON billing_subscriptions_v2 (camera_id) WHERE status IN ('scheduled', 'active', 'suspended')",
    "CREATE INDEX IF NOT EXISTS ix_camera_access_camera_id ON camera_access (camera_id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_access_id ON camera_access (id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_access_invitation_id ON camera_access (invitation_id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_access_requests_camera_id ON camera_access_requests (camera_id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_access_requests_id ON camera_access_requests (id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_access_requests_requester_id ON camera_access_requests (requester_id)",
    "CREATE INDEX IF NOT EXISTS ix_camera_access_requests_status ON camera_access_requests (status)",
    "CREATE INDEX IF NOT EXISTS ix_camera_invitations_id ON camera_invitations (id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_camera_invitations_token ON camera_invitations (token)",
    "CREATE INDEX IF NOT EXISTS ix_gdrive_jobs_id ON gdrive_jobs (id)",
    "CREATE INDEX IF NOT EXISTS ix_google_drive_credentials_id ON google_drive_credentials (id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_google_drive_credentials_user_id ON google_drive_credentials (user_id)",
    "CREATE INDEX IF NOT EXISTS ix_guest_grants_camera_id ON guest_grants (camera_id)",
    "CREATE INDEX IF NOT EXISTS ix_guest_grants_id ON guest_grants (id)",
    "CREATE INDEX IF NOT EXISTS ix_guest_grants_user_id ON guest_grants (user_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_guest_grants_active ON guest_grants (camera_id, user_id) WHERE revoked_at IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_invite_tokens_id ON invite_tokens (id)",
    "CREATE INDEX IF NOT EXISTS ix_line_bind_codes_code ON line_bind_codes (code)",
    "CREATE INDEX IF NOT EXISTS ix_line_bind_codes_user_id ON line_bind_codes (user_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_line_bind_sessions_sid ON line_bind_sessions (sid)",
    "CREATE INDEX IF NOT EXISTS ix_line_bind_sessions_user_id ON line_bind_sessions (user_id)",
    "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_id ON refresh_tokens (id)",
    "CREATE INDEX IF NOT EXISTS ix_tech_support_grants_id ON tech_support_grants (id)",
    "CREATE INDEX IF NOT EXISTS ix_timelapse_jobs_effective_time ON timelapse_jobs (coalesce(completed_at, created_at))",
    "CREATE INDEX IF NOT EXISTS ix_timelapse_jobs_id ON timelapse_jobs (id)",
    "CREATE INDEX IF NOT EXISTS ix_user_line_accounts_line_user_id ON user_line_accounts (line_user_id)",
    "CREATE INDEX IF NOT EXISTS ix_user_line_accounts_user_id ON user_line_accounts (user_id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_bill_customer_status ON billing_bills (customer_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_billing_bill_status_due ON billing_bills (status, due_date)",
    "CREATE INDEX IF NOT EXISTS ix_billing_bills_camera_id ON billing_bills (camera_id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_bills_id ON billing_bills (id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_bills_pending_report_id ON billing_bills (pending_report_id)",
    "CREATE INDEX IF NOT EXISTS ix_billing_bills_subscription_id ON billing_bills (subscription_id)",
]


def _add_signup_limit(conn) -> None:
    """分享連結的自助建帳上限。NULL 代表「可建 10 人」，所以欄位第一次加上時，既有連結必須在
    同一個交易內回填 0，不得追溯獲得建帳能力。欄位早已存在時不可再回填：那些 NULL 是部署後
    才建立的正常連結。"""
    existed = conn.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'camera_invitations' AND column_name = 'signup_limit'"
    )).fetchone()
    if not existed:
        conn.execute(text("ALTER TABLE camera_invitations ADD COLUMN signup_limit INTEGER"))
        conn.execute(text("UPDATE camera_invitations SET signup_limit = 0"))


def upgrade() -> None:
    conn = op.get_bind()
    for stmt in TABLES + LEGACY_ALTERS:
        conn.execute(text(stmt))
    _add_signup_limit(conn)
    for stmt in INDEXES:
        conn.execute(text(stmt))


def downgrade() -> None:
    raise NotImplementedError("baseline 不提供 downgrade；要還原請用備份")
