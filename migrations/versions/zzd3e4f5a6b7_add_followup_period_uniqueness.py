"""prevent duplicate employee accomplishment reports for one period"""

from alembic import op
import sqlalchemy as sa


revision = "zzd3e4f5a6b7"
down_revision = "zzc2d3e4f5a6"
branch_labels = None
depends_on = None


TABLE_NAME = "employee_followup_reports"
UNIQUE_NAME = "uq_followup_employee_period"
OLD_INDEX_NAME = "ix_followup_employee_period"
PERIOD_COLUMNS = ("employee_user_id", "period_start", "period_end")


def _index_names(bind) -> set[str]:
    return {
        str(index["name"])
        for index in sa.inspect(bind).get_indexes(TABLE_NAME)
        if index.get("name")
    }


def _unique_constraint_names(bind) -> set[str]:
    return {
        str(constraint["name"])
        for constraint in sa.inspect(bind).get_unique_constraints(TABLE_NAME)
        if constraint.get("name")
    }


def _assert_no_duplicate_periods(bind) -> None:
    duplicate = bind.execute(
        sa.text(
            f"SELECT employee_user_id, period_start, period_end "
            f"FROM {TABLE_NAME} "
            f"GROUP BY employee_user_id, period_start, period_end "
            f"HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate:
        raise RuntimeError(
            "Cannot add the employee follow-up period guard: duplicate "
            f"report rows exist for employee={duplicate[0]}, "
            f"period_start={duplicate[1]}, period_end={duplicate[2]}. "
            "Delete the older duplicate report and rerun the migration."
        )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE_NAME not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns(TABLE_NAME)}
    if not set(PERIOD_COLUMNS).issubset(columns):
        return

    _assert_no_duplicate_periods(bind)
    if UNIQUE_NAME not in _unique_constraint_names(bind):
        with op.batch_alter_table(TABLE_NAME, schema=None) as batch_op:
            batch_op.create_unique_constraint(UNIQUE_NAME, list(PERIOD_COLUMNS))

    if OLD_INDEX_NAME in _index_names(bind):
        op.drop_index(OLD_INDEX_NAME, table_name=TABLE_NAME)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE_NAME not in inspector.get_table_names():
        return

    if UNIQUE_NAME in _unique_constraint_names(bind):
        with op.batch_alter_table(TABLE_NAME, schema=None) as batch_op:
            batch_op.drop_constraint(UNIQUE_NAME, type_="unique")

    if OLD_INDEX_NAME not in _index_names(bind):
        op.create_index(
            OLD_INDEX_NAME,
            TABLE_NAME,
            list(PERIOD_COLUMNS),
            unique=False,
        )
