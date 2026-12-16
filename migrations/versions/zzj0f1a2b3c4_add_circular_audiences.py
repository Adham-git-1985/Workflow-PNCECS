"""add multi-audience targeting to portal circulars

Revision ID: zzj0f1a2b3c4
Revises: zzi9e0f1a2b3
Create Date: 2026-12-16 00:00:00

"""

from alembic import op
import sqlalchemy as sa


revision = "zzj0f1a2b3c4"
down_revision = "zzi9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portal_circular_audiences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("circular_id", sa.Integer(), nullable=False),
        sa.Column("scope_type", sa.String(length=20), nullable=False),
        sa.Column("target_directorate_id", sa.Integer(), nullable=True),
        sa.Column("target_department_id", sa.Integer(), nullable=True),
        sa.Column("target_user_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["circular_id"], ["portal_circulars.id"]),
        sa.ForeignKeyConstraint(["target_directorate_id"], ["directorates.id"]),
        sa.ForeignKeyConstraint(["target_department_id"], ["departments.id"]),
        sa.ForeignKeyConstraint(["target_user_id"], ["users.id"]),
        sa.CheckConstraint(
            "scope_type IN ('ALL','DIRECTORATE','DEPARTMENT','USERS')",
            name="ck_portal_circular_audience_scope_type",
        ),
        sa.CheckConstraint(
            "(scope_type='ALL' AND target_directorate_id IS NULL AND target_department_id IS NULL AND target_user_id IS NULL) OR "
            "(scope_type='DIRECTORATE' AND target_directorate_id IS NOT NULL AND target_department_id IS NULL AND target_user_id IS NULL) OR "
            "(scope_type='DEPARTMENT' AND target_directorate_id IS NULL AND target_department_id IS NOT NULL AND target_user_id IS NULL) OR "
            "(scope_type='USERS' AND target_directorate_id IS NULL AND target_department_id IS NULL AND target_user_id IS NOT NULL)",
            name="ck_portal_circular_audience_target_fields",
        ),
        sa.UniqueConstraint(
            "circular_id",
            "scope_type",
            "target_directorate_id",
            "target_department_id",
            "target_user_id",
            name="uq_portal_circular_audience_target",
        ),
    )
    op.create_index(
        "ix_portal_circular_audiences_circular_id",
        "portal_circular_audiences",
        ["circular_id"],
        unique=False,
    )
    op.create_index(
        "ix_portal_circular_audiences_target_user_id",
        "portal_circular_audiences",
        ["target_user_id"],
        unique=False,
    )
    op.create_index(
        "ix_portal_circular_audiences_circular",
        "portal_circular_audiences",
        ["circular_id", "id"],
        unique=False,
    )
    op.create_index(
        "ix_portal_circular_audiences_user",
        "portal_circular_audiences",
        ["target_user_id", "scope_type"],
        unique=False,
    )
    op.create_index(
        "ix_portal_circular_audiences_target_directorate_id",
        "portal_circular_audiences",
        ["target_directorate_id"],
        unique=False,
    )
    op.create_index(
        "ix_portal_circular_audiences_target_department_id",
        "portal_circular_audiences",
        ["target_department_id"],
        unique=False,
    )

    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            "SELECT id, target_scope, target_directorate_id, target_department_id "
            "FROM portal_circulars"
        )
    ).mappings()
    insert = sa.text(
        "INSERT INTO portal_circular_audiences "
        "(circular_id, scope_type, target_directorate_id, target_department_id, target_user_id) "
        "VALUES (:circular_id, :scope_type, :target_directorate_id, :target_department_id, NULL)"
    )
    for row in rows:
        scope_type = (row["target_scope"] or "ALL").strip().upper()
        if scope_type not in {"ALL", "DIRECTORATE", "DEPARTMENT"}:
            continue
        connection.execute(
            insert,
            {
                "circular_id": row["id"],
                "scope_type": scope_type,
                "target_directorate_id": row["target_directorate_id"] if scope_type == "DIRECTORATE" else None,
                "target_department_id": row["target_department_id"] if scope_type == "DEPARTMENT" else None,
            },
        )


def downgrade() -> None:
    op.drop_index(
        "ix_portal_circular_audiences_target_user_id",
        table_name="portal_circular_audiences",
    )
    op.drop_index(
        "ix_portal_circular_audiences_circular_id",
        table_name="portal_circular_audiences",
    )
    op.drop_index(
        "ix_portal_circular_audiences_target_department_id",
        table_name="portal_circular_audiences",
    )
    op.drop_index(
        "ix_portal_circular_audiences_target_directorate_id",
        table_name="portal_circular_audiences",
    )
    op.drop_index(
        "ix_portal_circular_audiences_user",
        table_name="portal_circular_audiences",
    )
    op.drop_index(
        "ix_portal_circular_audiences_circular",
        table_name="portal_circular_audiences",
    )
    op.drop_table("portal_circular_audiences")
