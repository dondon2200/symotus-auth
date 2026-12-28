"""開機通知個人開關表，並由 camera_access.notify_on_online 回填（子專案 5）。

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "camera_notify_prefs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("camera_id", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("user_id", "camera_id", name="uq_camera_notify_pref"),
    )
    op.create_index("ix_camera_notify_prefs_camera_id", "camera_notify_prefs", ["camera_id"])
    # 舊資料可能有重複列：任一列開著就會收到通知，所以用 bool_or 合併
    op.execute("""
        INSERT INTO camera_notify_prefs (user_id, camera_id, enabled, updated_at)
        SELECT user_id, camera_id, bool_or(notify_on_online), now() AT TIME ZONE 'utc'
        FROM camera_access GROUP BY user_id, camera_id
    """)


def downgrade() -> None:
    op.drop_table("camera_notify_prefs")
