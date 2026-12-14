"""store multi-person attendance-delay assignment rounds

Revision ID: zzg6b7c8d9e0
Revises: zzf5a6b7c8d9
Create Date: 2026-12-15
"""

from alembic import op
import sqlalchemy as sa


revision = "zzg6b7c8d9e0"
down_revision = "zzf5a6b7c8d9"
branch_labels = None
depends_on = None


TABLE = "hr_attendance_delay_assignment"


def upgrade() -> None:
    bind = op.get_bind()
    if TABLE in set(sa.inspect(bind).get_table_names()):
        return

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("assigned_by_id", sa.Integer(), nullable=False),
        sa.Column("round_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="PENDING"),
        sa.Column("assignment_note", sa.Text(), nullable=True),
        sa.Column("response_note", sa.Text(), nullable=True),
        sa.Column("assigned_at", sa.DateTime(), nullable=False),
        sa.Column("responded_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["case_id"], ["hr_attendance_delay_request.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["assigned_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "case_id",
            "round_no",
            "user_id",
            name="uq_hr_attendance_delay_assignment_round_user",
        ),
    )
    op.create_index("ix_hr_attendance_delay_assignment_case_id", TABLE, ["case_id"])
    op.create_index("ix_hr_attendance_delay_assignment_user_id", TABLE, ["user_id"])
    op.create_index("ix_hr_attendance_delay_assignment_assigned_by_id", TABLE, ["assigned_by_id"])
    op.create_index("ix_hr_attendance_delay_assignment_round_no", TABLE, ["round_no"])
    op.create_index("ix_hr_attendance_delay_assignment_status", TABLE, ["status"])
    op.create_index("ix_hr_attendance_delay_assignment_assigned_at", TABLE, ["assigned_at"])
    op.create_index("ix_hr_attendance_delay_assignment_responded_at", TABLE, ["responded_at"])
    op.create_index(
        "ix_hr_attendance_delay_assignment_case_round_status",
        TABLE,
        ["case_id", "round_no", "status"],
    )


def downgrade() -> None:
    op.drop_table(TABLE)
