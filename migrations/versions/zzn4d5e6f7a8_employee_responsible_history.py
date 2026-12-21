"""Allow repeat manager appointments in employee assignment history."""
from alembic import op
import sqlalchemy as sa


revision = "zzn4d5e6f7a8"
down_revision = "zzm3c4d5e6f7"
branch_labels = depends_on = None

TABLE = "employee_responsible_assignment"
PAIR_CONSTRAINT = "uq_employee_responsible_assignment_pair"


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE):
        return

    unique_names = {
        constraint.get("name")
        for constraint in sa.inspect(bind).get_unique_constraints(TABLE)
    }
    if PAIR_CONSTRAINT in unique_names:
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            batch_op.drop_constraint(PAIR_CONSTRAINT, type_="unique")


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE):
        return

    duplicate_pair = bind.execute(sa.text(f"""
        SELECT employee_user_id, responsible_user_id
        FROM {TABLE}
        GROUP BY employee_user_id, responsible_user_id
        HAVING COUNT(*) > 1
        LIMIT 1
    """)).first()
    if duplicate_pair:
        raise RuntimeError(
            "Cannot restore the employee/responsible unique constraint while "
            "the assignment history contains repeated managers."
        )

    unique_names = {
        constraint.get("name")
        for constraint in sa.inspect(bind).get_unique_constraints(TABLE)
    }
    if PAIR_CONSTRAINT not in unique_names:
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            batch_op.create_unique_constraint(
                PAIR_CONSTRAINT,
                ["employee_user_id", "responsible_user_id"],
            )
