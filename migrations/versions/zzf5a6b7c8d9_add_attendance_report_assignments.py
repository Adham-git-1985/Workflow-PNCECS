"""add independent employee placement for the printed attendance report

Revision ID: zzf5a6b7c8d9
Revises: zze4f5a6b7c8
Create Date: 2026-12-13
"""

from alembic import op
import sqlalchemy as sa


revision = "zzf5a6b7c8d9"
down_revision = "zze4f5a6b7c8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "attendance_report_assignment" in set(sa.inspect(bind).get_table_names()):
        return

    op.create_table(
        "attendance_report_assignment",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("group_key", sa.String(length=64), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "group_key",
            name="uq_attendance_report_assignment_user_group",
        ),
    )
    op.create_index(
        "ix_attendance_report_assignment_user_id",
        "attendance_report_assignment",
        ["user_id"],
    )
    op.create_index(
        "ix_attendance_report_assignment_group_key",
        "attendance_report_assignment",
        ["group_key"],
    )
    op.create_index(
        "ix_attendance_report_assignment_group_order",
        "attendance_report_assignment",
        ["group_key", "sort_order", "id"],
    )


def downgrade() -> None:
    op.drop_table("attendance_report_assignment")
