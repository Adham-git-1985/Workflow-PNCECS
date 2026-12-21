"""store yearly attendance-delay rejection counts and HR recommendations

Revision ID: zzo5a6b7c8d9
Revises: zzo1a2b3c4d5e
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa


revision = "zzo5a6b7c8d9"
down_revision = "zzo1a2b3c4d5e"
branch_labels = None
depends_on = None


TABLE = "hr_attendance_delay_request"
DISCIPLINE_TABLE = "hr_disciplinary_case"
DISCIPLINE_INDEX = "uq_hr_disciplinary_case_attendance_delay_case"


def upgrade() -> None:
    bind = op.get_bind()
    if TABLE not in set(sa.inspect(bind).get_table_names()):
        return

    columns = {column["name"] for column in sa.inspect(bind).get_columns(TABLE)}
    if "rejection_year_count" not in columns:
        op.add_column(TABLE, sa.Column("rejection_year_count", sa.Integer(), nullable=True))
    if "disciplinary_recommendation" not in columns:
        op.add_column(TABLE, sa.Column("disciplinary_recommendation", sa.String(length=30), nullable=True))

    if DISCIPLINE_TABLE in set(sa.inspect(bind).get_table_names()):
        discipline_columns = {
            column["name"]
            for column in sa.inspect(bind).get_columns(DISCIPLINE_TABLE)
        }
        if "attendance_delay_case_id" not in discipline_columns:
            op.add_column(
                DISCIPLINE_TABLE,
                sa.Column("attendance_delay_case_id", sa.Integer(), nullable=True),
            )
        indexes = {
            index["name"]
            for index in sa.inspect(bind).get_indexes(DISCIPLINE_TABLE)
        }
        if DISCIPLINE_INDEX not in indexes:
            op.create_index(
                DISCIPLINE_INDEX,
                DISCIPLINE_TABLE,
                ["attendance_delay_case_id"],
                unique=True,
            )


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if DISCIPLINE_TABLE in tables:
        indexes = {
            index["name"]
            for index in sa.inspect(bind).get_indexes(DISCIPLINE_TABLE)
        }
        if DISCIPLINE_INDEX in indexes:
            op.drop_index(DISCIPLINE_INDEX, table_name=DISCIPLINE_TABLE)
        columns = {
            column["name"]
            for column in sa.inspect(bind).get_columns(DISCIPLINE_TABLE)
        }
        if "attendance_delay_case_id" in columns:
            with op.batch_alter_table(DISCIPLINE_TABLE) as batch_op:
                batch_op.drop_column("attendance_delay_case_id")

    if TABLE in tables:
        columns = {column["name"] for column in sa.inspect(bind).get_columns(TABLE)}
        with op.batch_alter_table(TABLE) as batch_op:
            if "disciplinary_recommendation" in columns:
                batch_op.drop_column("disciplinary_recommendation")
            if "rejection_year_count" in columns:
                batch_op.drop_column("rejection_year_count")
