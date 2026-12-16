"""add per-employee HR deduction reversal state

Revision ID: zzi9e0f1a2b3
Revises: zzh7c8d9e0f1
Create Date: 2026-12-16
"""

from alembic import op
import sqlalchemy as sa


revision = "zzi9e0f1a2b3"
down_revision = "zzh7c8d9e0f1"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "hr_att_deduction_item" not in tables:
        return

    columns = {
        column["name"]
        for column in inspector.get_columns("hr_att_deduction_item")
    }
    indexes = {
        index.get("name")
        for index in inspector.get_indexes("hr_att_deduction_item")
        if index.get("name")
    }
    foreign_keys = inspector.get_foreign_keys("hr_att_deduction_item")
    has_reversed_by_fk = any(
        "reversed_by_id" in (foreign_key.get("constrained_columns") or [])
        and foreign_key.get("referred_table") == "users"
        for foreign_key in foreign_keys
    )

    with op.batch_alter_table("hr_att_deduction_item") as batch:
        if "reversed_at" not in columns:
            batch.add_column(sa.Column("reversed_at", sa.DateTime(), nullable=True))
        if "reversed_by_id" not in columns:
            batch.add_column(sa.Column("reversed_by_id", sa.Integer(), nullable=True))
        if "reversal_note" not in columns:
            batch.add_column(sa.Column("reversal_note", sa.Text(), nullable=True))
        if not has_reversed_by_fk:
            batch.create_foreign_key(
                "fk_hr_att_deduction_item_reversed_by",
                "users",
                ["reversed_by_id"],
                ["id"],
            )
        if "ix_hr_att_deduction_item_reversed_at" not in indexes:
            batch.create_index("ix_hr_att_deduction_item_reversed_at", ["reversed_at"])
        if "ix_hr_att_deduction_item_reversed_by_id" not in indexes:
            batch.create_index("ix_hr_att_deduction_item_reversed_by_id", ["reversed_by_id"])


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "hr_att_deduction_item" not in inspector.get_table_names():
        return

    columns = {
        column["name"]
        for column in inspector.get_columns("hr_att_deduction_item")
    }
    indexes = {
        index.get("name")
        for index in inspector.get_indexes("hr_att_deduction_item")
        if index.get("name")
    }
    foreign_keys = {
        foreign_key.get("name")
        for foreign_key in inspector.get_foreign_keys("hr_att_deduction_item")
        if foreign_key.get("name")
    }

    with op.batch_alter_table("hr_att_deduction_item") as batch:
        if "ix_hr_att_deduction_item_reversed_by_id" in indexes:
            batch.drop_index("ix_hr_att_deduction_item_reversed_by_id")
        if "ix_hr_att_deduction_item_reversed_at" in indexes:
            batch.drop_index("ix_hr_att_deduction_item_reversed_at")
        if "fk_hr_att_deduction_item_reversed_by" in foreign_keys:
            batch.drop_constraint(
                "fk_hr_att_deduction_item_reversed_by",
                type_="foreignkey",
            )
        if "reversal_note" in columns:
            batch.drop_column("reversal_note")
        if "reversed_by_id" in columns:
            batch.drop_column("reversed_by_id")
        if "reversed_at" in columns:
            batch.drop_column("reversed_at")
