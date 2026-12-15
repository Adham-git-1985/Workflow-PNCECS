"""add standalone attendance schedule change workflow snapshots

Revision ID: zzh7c8d9e0f1
Revises: zzg6b7c8d9e0
Create Date: 2026-12-15
"""

from alembic import op
import sqlalchemy as sa


revision = "zzh7c8d9e0f1"
down_revision = "zzg6b7c8d9e0"
branch_labels = None
depends_on = None


TABLE = "hr_attendance_schedule_change_request"


def upgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table(TABLE):
        return

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workflow_request_id", sa.Integer(), nullable=False),
        sa.Column("employee_id", sa.Integer(), nullable=False),
        sa.Column("source_plan_id", sa.Integer(), nullable=True),
        sa.Column("period_start", sa.String(length=10), nullable=False),
        sa.Column("period_end", sa.String(length=10), nullable=False),
        sa.Column("change_scope", sa.String(length=16), nullable=False, server_default="PERMANENT"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("current_schedule_json", sa.Text(), nullable=False),
        sa.Column("requested_schedule_json", sa.Text(), nullable=False),
        sa.Column("comparison_text", sa.Text(), nullable=False),
        sa.Column("manager_user_id", sa.Integer(), nullable=False),
        sa.Column("general_director_user_id", sa.Integer(), nullable=False),
        sa.Column("hr_approver_user_id", sa.Integer(), nullable=False),
        sa.Column("secretary_general_user_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="PENDING"),
        sa.Column("applied_plan_id", sa.Integer(), nullable=True),
        sa.Column("activated_at", sa.DateTime(), nullable=True),
        sa.Column("activated_by_id", sa.Integer(), nullable=True),
        sa.Column("rejected_at", sa.DateTime(), nullable=True),
        sa.Column("rejected_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["workflow_request_id"], ["workflow_request.id"]),
        sa.ForeignKeyConstraint(["employee_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["source_plan_id"], ["hr_attendance_schedule_plan.id"]),
        sa.ForeignKeyConstraint(["applied_plan_id"], ["hr_attendance_schedule_plan.id"]),
        sa.ForeignKeyConstraint(["manager_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["general_director_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["hr_approver_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["secretary_general_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["activated_by_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["rejected_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workflow_request_id", name="uq_hr_att_schedule_change_workflow_request"),
    )
    op.create_index(
        "ix_hr_attendance_schedule_change_request_employee_id",
        TABLE,
        ["employee_id"],
    )
    op.create_index(
        "ix_hr_attendance_schedule_change_request_source_plan_id",
        TABLE,
        ["source_plan_id"],
    )
    op.create_index(
        "ix_hr_attendance_schedule_change_request_period_start",
        TABLE,
        ["period_start"],
    )
    op.create_index(
        "ix_hr_att_schedule_change_status_period",
        TABLE,
        ["status", "period_start", "id"],
    )
    op.create_index(
        "ix_hr_att_schedule_change_employee_status",
        TABLE,
        ["employee_id", "status", "updated_at"],
    )


def downgrade() -> None:
    op.drop_table(TABLE)
