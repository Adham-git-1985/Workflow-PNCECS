"""add composite indexes used by portal home and meeting workflows

Revision ID: zzc2d3e4f5a6
Revises: zzb1c2d3e4f5
"""

from alembic import op
import sqlalchemy as sa


revision = "zzc2d3e4f5a6"
down_revision = "zzb1c2d3e4f5"
branch_labels = None
depends_on = None


INDEXES = {
    "audit_log": (
        (
            "ix_audit_target_action_request",
            ("target_type", "target_id", "action", "request_id"),
        ),
    ),
    "portal_meetings": (
        (
            "ix_portal_meetings_owner_start_id",
            ("created_by_user_id", "start_at", "id"),
        ),
    ),
    "portal_meeting_participants": (
        (
            "ix_portal_meeting_participants_user_meeting",
            ("user_id", "meeting_id"),
        ),
    ),
    "portal_meeting_permissions": (
        (
            "ix_portal_meeting_permissions_user_permission_meeting",
            ("user_id", "permission", "meeting_id"),
        ),
    ),
    "portal_meeting_tasks": (
        (
            "ix_portal_meeting_tasks_meeting_status_due",
            ("meeting_id", "status", "due_date"),
        ),
        (
            "ix_portal_meeting_tasks_meeting_created",
            ("meeting_id", "created_at"),
        ),
    ),
}


def _index_names(bind, table_name: str) -> set[str]:
    if bind.dialect.name == "sqlite":
        return {
            str(row[0])
            for row in bind.execute(
                sa.text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'index' AND tbl_name = :table_name"
                ),
                {"table_name": table_name},
            )
            if row[0]
        }
    if bind.dialect.name == "postgresql":
        return {
            str(row[0])
            for row in bind.execute(
                sa.text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE tablename = :table_name"
                ),
                {"table_name": table_name},
            )
            if row[0]
        }
    return {
        index["name"]
        for index in sa.inspect(bind).get_indexes(table_name)
        if index.get("name")
    }


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for table_name, definitions in INDEXES.items():
        if table_name not in tables:
            continue
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        existing = _index_names(bind, table_name)
        for index_name, index_columns in definitions:
            if index_name not in existing and set(index_columns).issubset(columns):
                op.create_index(index_name, table_name, list(index_columns), unique=False)


def downgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for table_name, definitions in reversed(tuple(INDEXES.items())):
        if table_name not in tables:
            continue
        existing = _index_names(bind, table_name)
        for index_name, _columns in reversed(definitions):
            if index_name in existing:
                op.drop_index(index_name, table_name=table_name)
