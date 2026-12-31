"""暫停訂閱時停拍、停上傳：每台相機一列「想要的狀態」與送達紀錄。

要獨立存下來，因為 Camera Backend 可能剛好連不上：背景工作依這張表補送，
沒送到的恢復要求不會遺失（停拍期間的照片補不回來）。只加新表，不搬資料：
升級前就已暫停的訂閱不會因為部署而突然停拍。

Revision ID: 0003
Revises: 0002
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "camera_service_holds",
        sa.Column("camera_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("subscription_id", sa.Integer(), sa.ForeignKey("billing_subscriptions_v2.id"), nullable=False),
        sa.Column("hold", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=40), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("camera_service_holds")
