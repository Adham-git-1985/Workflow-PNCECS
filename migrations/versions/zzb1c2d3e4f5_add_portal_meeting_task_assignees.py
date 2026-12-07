"""allow multiple assignees on post-meeting tasks

Revision ID: zzb1c2d3e4f5
Revises: zza0b1c2d3e4
"""

from alembic import op
import sqlalchemy as sa


revision = "zzb1c2d3e4f5"
down_revision = "zza0b1c2d3e4"
branch_labels = None
depends_on = None


TABLE = "portal_meeting_task_assignees"
TASK_INDEX = "ix_portal_meeting_task_assignees_task_id"
USER_INDEX = "ix_portal_meeting_task_assignees_user_id"
USER_TASK_INDEX = "ix_portal_meeting_task_assignees_user_task"


def _table_names(bind):
    return set(sa.inspect(bind).get_table_names())


def _index_names(bind):
    return {
        index["name"]
        for index in sa.inspect(bind).get_indexes(TABLE)
        if index.get("name")
    }


def upgrade():
    bind = op.get_bind()
    if TABLE not in _table_names(bind):
        op.create_table(
            TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("task_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.ForeignKeyConstraint(["task_id"], ["portal_meeting_tasks.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.UniqueConstraint(
                "task_id",
                "user_id",
                name="uq_portal_meeting_task_assignee",
            ),
        )

    existing_indexes = _index_names(bind)
    if TASK_INDEX not in existing_indexes:
        op.create_index(TASK_INDEX, TABLE, ["task_id"], unique=False)
    if USER_INDEX not in existing_indexes:
        op.create_index(USER_INDEX, TABLE, ["user_id"], unique=False)
    if USER_TASK_INDEX not in existing_indexes:
        op.create_index(USER_TASK_INDEX, TABLE, ["user_id", "task_id"], unique=False)

    # Backfill one association for every legacy single-assignee task.  This is
    # idempotent because the runtime schema sync may create the table before
    # Alembic is run on an existing SQLite installation.
    if bind.dialect.name == "sqlite":
        op.execute(sa.text(
            f"INSERT OR IGNORE INTO {TABLE} (task_id, user_id) "
            "SELECT id, assignee_user_id FROM portal_meeting_tasks "
            "WHERE assignee_user_id IS NOT NULL"
        ))
    else:
        op.execute(sa.text(
            f"INSERT INTO {TABLE} (task_id, user_id) "
            "SELECT t.id, t.assignee_user_id FROM portal_meeting_tasks t "
            f"WHERE t.assignee_user_id IS NOT NULL AND NOT EXISTS ("
            f"SELECT 1 FROM {TABLE} a WHERE a.task_id = t.id "
            "AND a.user_id = t.assignee_user_id)"
        ))


def downgrade():
    bind = op.get_bind()
    if TABLE not in _table_names(bind):
        return
    existing_indexes = _index_names(bind)
    for index_name in (USER_TASK_INDEX, USER_INDEX, TASK_INDEX):
        if index_name in existing_indexes:
            op.drop_index(index_name, table_name=TABLE)
    op.drop_table(TABLE)
