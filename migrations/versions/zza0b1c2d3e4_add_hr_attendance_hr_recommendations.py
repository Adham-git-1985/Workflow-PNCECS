"""add HR attendance recommendations for Secretary General review

Revision ID: zza0b1c2d3e4
Revises: zy4d5e6f7a8b
Create Date: 2026-12-02 00:00:00
"""

from alembic import op
import sqlalchemy as sa


revision = "zza0b1c2d3e4"
down_revision = "zy4d5e6f7a8b"
branch_labels = None
depends_on = None


TABLE = "hr_attendance_hr_recommendation"


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE in set(inspector.get_table_names()):
        return

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("recommendation_number", sa.String(length=32), nullable=False),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("initiated_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("from_date", sa.String(length=10), nullable=False),
        sa.Column("to_date", sa.String(length=10), nullable=False),
        sa.Column("month_label", sa.String(length=80), nullable=True),
        sa.Column("hr_recommendation", sa.Text(), nullable=False),
        sa.Column("attendance_snapshot_json", sa.Text(), nullable=False),
        sa.Column("analysis_snapshot_json", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default="PENDING_SECRETARY",
        ),
        sa.Column("viewed_at", sa.DateTime(), nullable=True),
        sa.Column("viewed_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("secretary_direction", sa.Text(), nullable=True),
        sa.Column("secretary_action_at", sa.DateTime(), nullable=True),
        sa.Column("secretary_action_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.UniqueConstraint("recommendation_number", name="uq_hr_attendance_hr_recommendation_number"),
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_recommendation_number",
        TABLE,
        ["recommendation_number"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_employee_id",
        TABLE,
        ["employee_id"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_initiated_by_id",
        TABLE,
        ["initiated_by_id"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_status",
        TABLE,
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_viewed_by_id",
        TABLE,
        ["viewed_by_id"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_secretary_action_by_id",
        TABLE,
        ["secretary_action_by_id"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_created_at",
        TABLE,
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_status_created",
        TABLE,
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_hr_attendance_hr_recommendation_employee_period",
        TABLE,
        ["employee_id", "from_date", "to_date"],
        unique=False,
    )


def downgrade():
    bind = op.get_bind()
    if TABLE not in set(sa.inspect(bind).get_table_names()):
        return
    op.drop_table(TABLE)
