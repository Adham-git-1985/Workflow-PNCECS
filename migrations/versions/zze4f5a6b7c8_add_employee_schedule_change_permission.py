"""add per-user permission for employee work-schedule change requests

Revision ID: zze4f5a6b7c8
Revises: zzd3e4f5a6b7
Create Date: 2026-12-08
"""

from alembic import op
import sqlalchemy as sa


revision = "zze4f5a6b7c8"
down_revision = "zzd3e4f5a6b7"
branch_labels = None
depends_on = None


PERMISSION_KEY = "HR_ATTENDANCE_SCHEDULE_CHANGE"


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if not {"employee_file", "user_permission"}.issubset(tables):
        return

    bind.execute(
        sa.text(
            "INSERT INTO user_permission (user_id, key, is_allowed, created_at) "
            "SELECT DISTINCT ef.user_id, :permission, 1, CURRENT_TIMESTAMP "
            "FROM employee_file ef "
            "WHERE ef.user_id IS NOT NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM user_permission up "
            "  WHERE up.user_id = ef.user_id AND up.key = :permission"
            ")"
        ),
        {"permission": PERMISSION_KEY},
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "user_permission" not in set(sa.inspect(bind).get_table_names()):
        return
    bind.execute(
        sa.text("DELETE FROM user_permission WHERE key = :permission"),
        {"permission": PERMISSION_KEY},
    )
