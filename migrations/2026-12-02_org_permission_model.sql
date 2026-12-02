-- 組織制權限（子專案 2）：新表與既有表補欄位。main.py startup 的 create_all＋ALTER 會自動套用；
-- 此檔留作紀錄與手動套用，可重跑。設計：symotus-frontend docs/superpowers/specs/2026-12-02-org-permission-model-design.md
CREATE TABLE IF NOT EXISTS organizations (
  id SERIAL PRIMARY KEY,
  name VARCHAR NOT NULL,
  tier VARCHAR NOT NULL,
  status VARCHAR NOT NULL DEFAULT 'active',
  merged_into_id INTEGER REFERENCES organizations(id),
  created_at TIMESTAMP,
  created_by INTEGER
);
CREATE INDEX IF NOT EXISTS ix_organizations_tier ON organizations (tier);

CREATE TABLE IF NOT EXISTS job_role_permissions (
  id SERIAL PRIMARY KEY,
  tier VARCHAR NOT NULL,
  job_role VARCHAR NOT NULL,
  action VARCHAR NOT NULL,
  allowed BOOLEAN NOT NULL DEFAULT FALSE,
  updated_at TIMESTAMP,
  updated_by INTEGER,
  CONSTRAINT uq_job_role_action UNIQUE (job_role, action)
);

CREATE TABLE IF NOT EXISTS camera_ownership (
  camera_id INTEGER PRIMARY KEY,
  reseller_org_id INTEGER REFERENCES organizations(id),
  source VARCHAR NOT NULL DEFAULT 'sync',
  updated_at TIMESTAMP,
  updated_by INTEGER
);

CREATE TABLE IF NOT EXISTS camera_grants (
  id SERIAL PRIMARY KEY,
  camera_id INTEGER NOT NULL,
  org_id INTEGER NOT NULL REFERENCES organizations(id),
  granted_by_org_id INTEGER NOT NULL REFERENCES organizations(id),
  level VARCHAR NOT NULL,
  created_by INTEGER,
  created_at TIMESTAMP,
  revoked_at TIMESTAMP,
  revoke_reason VARCHAR
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_camera_grants_active ON camera_grants (camera_id, org_id) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS guest_grants (
  id SERIAL PRIMARY KEY,
  camera_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL REFERENCES users(id),
  invitation_id INTEGER,
  level VARCHAR NOT NULL,
  created_at TIMESTAMP,
  revoked_at TIMESTAMP,
  revoke_reason VARCHAR
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_guest_grants_active ON guest_grants (camera_id, user_id) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS reseller_customers (
  id SERIAL PRIMARY KEY,
  reseller_org_id INTEGER NOT NULL REFERENCES organizations(id),
  end_user_org_id INTEGER NOT NULL REFERENCES organizations(id),
  created_by INTEGER,
  created_at TIMESTAMP,
  CONSTRAINT uq_reseller_customer UNIQUE (reseller_org_id, end_user_org_id)
);

CREATE TABLE IF NOT EXISTS permission_diffs (
  id SERIAL PRIMARY KEY,
  user_id INTEGER NOT NULL,
  camera_id INTEGER NOT NULL DEFAULT 0,
  action VARCHAR NOT NULL,
  path VARCHAR,
  legacy_result VARCHAR NOT NULL,
  new_result VARCHAR NOT NULL,
  reason TEXT,
  first_seen_at TIMESTAMP,
  last_seen_at TIMESTAMP,
  hits INTEGER NOT NULL DEFAULT 1,
  CONSTRAINT uq_permission_diff_key UNIQUE (user_id, camera_id, action, legacy_result, new_result)
);

CREATE TABLE IF NOT EXISTS permission_settings (
  key VARCHAR PRIMARY KEY,
  value VARCHAR,
  updated_at TIMESTAMP,
  updated_by INTEGER
);

ALTER TABLE users ADD COLUMN IF NOT EXISTS org_id INTEGER;
ALTER TABLE users ADD COLUMN IF NOT EXISTS job_role VARCHAR;
CREATE INDEX IF NOT EXISTS ix_users_org_id ON users (org_id);
ALTER TABLE camera_invitations ADD COLUMN IF NOT EXISTS org_id INTEGER;
CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_single_admin ON organizations (tier) WHERE tier = 'admin';
